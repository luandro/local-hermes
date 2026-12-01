#!/usr/bin/env python3
"""Tests for hermes02/dispatcher.py — frozen-action execution + crash reconciliation.
Stdlib only, fake executor (no root/Docker). HERMES-02 step 3 (agent-doable core).

Run: python3 -m unittest hermes02.test_dispatcher
"""
import tempfile
import unittest
from pathlib import Path

from hermes02.broker import Broker, Provenance
from hermes02.registrar import Registrar
from hermes02.dispatcher import Dispatcher

_RESOLVE = lambda k, s: {"version": 1, "image": "img@sha256:abc", "ports": ["8096:8096"],
                         "mounts": [], "network": "bridge", "user": "1000",
                         "capabilities": [], "security": [], "entrypoint": "/init",
                         "env_refs": [], "replace": None}
_RENDER = lambda pa: f"plano {pa.frozen.slug}"


def _prov(session="s1"):
    return Provenance("o1", "c1", "b1", "default", session, fresh_native=True, update_ref="u1")


class FakeExec:
    def __init__(self, fail=False):
        self.ran = {}
        self.fail = fail
    def execute(self, frozen, rt):
        if self.fail:
            raise RuntimeError("boom")
        self.ran[rt] = frozen.slug
        return {"status": "success", "detail": {"image": frozen.manifest["image"]}}
    def status(self, rt):
        return "success" if rt in self.ran else None


class DispatcherTest(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.b = Broker(self.d / "broker.json", owner_id="o1", chat_id="c1")
        self.reg = Registrar(self.d / "audit.json")

    def _approved(self, slug="jellyfin"):
        pa = self.b.propose({"kind": "selfhost-install", "params": {"slug": slug}},
                            _RESOLVE, _RENDER)
        self.b.approve(pa.action_id, _prov())
        return pa

    def test_success_and_audit(self):
        ex = FakeExec()
        disp = Dispatcher(self.b, self.reg, ex)
        pa = self._approved()
        res = disp.dispatch(pa.action_id, pa.frozen.action_hash, _prov())
        self.assertEqual(res.status, "success")
        self.assertEqual(list(ex.ran.values()), ["jellyfin"])   # executed the right slug
        # audit: claim + outcome present
        kinds = [e["body"]["kind"] for e in self.reg.events_for(pa.action_id)]
        self.assertIn("claim", kinds)
        self.assertIn("outcome", kinds)
        self.assertTrue(self.reg.verify_chain())

    def test_replay_rejected_no_second_exec(self):
        ex = FakeExec()
        disp = Dispatcher(self.b, self.reg, ex)
        pa = self._approved()
        disp.dispatch(pa.action_id, pa.frozen.action_hash, _prov())
        res2 = disp.dispatch(pa.action_id, pa.frozen.action_hash, _prov())
        self.assertEqual(res2.status, "rejected")
        self.assertEqual(len(ex.ran), 1)   # executed exactly once

    def test_unapproved_rejected(self):
        ex = FakeExec()
        disp = Dispatcher(self.b, self.reg, ex)
        pa = self.b.propose({"kind": "selfhost-install", "params": {"slug": "x"}}, _RESOLVE, _RENDER)
        res = disp.dispatch(pa.action_id, pa.frozen.action_hash, _prov())
        self.assertEqual(res.status, "rejected")
        self.assertEqual(len(ex.ran), 0)

    def test_executor_crash_indeterminate(self):
        ex = FakeExec(fail=True)
        disp = Dispatcher(self.b, self.reg, ex)
        pa = self._approved()
        res = disp.dispatch(pa.action_id, pa.frozen.action_hash, _prov())
        self.assertEqual(res.status, "indeterminate")

    def test_reconcile_after_crash(self):
        # claim persisted, executor crashed -> reconcile classifies (unknown -> hold)
        ex = FakeExec(fail=True)
        disp = Dispatcher(self.b, self.reg, ex)
        pa = self._approved()
        disp.dispatch(pa.action_id, pa.frozen.action_hash, _prov())
        # now the executor "knows" it actually succeeded (e.g. side effect happened)
        ex.ran["rt_" + pa.action_id] = pa.frozen.slug
        results = disp.reconcile()
        statuses = {r.action_id: r.status for r in results}
        self.assertEqual(statuses.get(pa.action_id), "success")
        # audit trail: an indeterminate outcome then a reclassified success (2 events),
        # and the claim was NOT re-executed (executor.ran unchanged by reconcile).
        outcomes = [o["body"]["detail"].get("status")
                    for o in self.reg.events_for_kind(pa.action_id, "outcome")]
        self.assertIn("indeterminate", outcomes)
        self.assertIn("success", outcomes)
        self.assertEqual(len(ex.ran), 1)
        self.assertTrue(self.reg.verify_chain())


class DrainTest(unittest.TestCase):
    """The run_dispatcher service loop: drain() executes owner-approved grants with no
    manual dispatch call — the P0 positive control at the unit level."""

    def test_drain_executes_approved_once(self):
        from hermes02.run_dispatcher import drain
        d = Path(tempfile.mkdtemp())
        b = Broker(d / "broker.json", owner_id="o1", chat_id="c1")
        reg = Registrar(d / "audit.json")
        ex = FakeExec()
        disp = Dispatcher(b, reg, ex)
        pa = b.propose({"kind": "selfhost-install", "params": {"slug": "x"}},
                       _RESOLVE, _RENDER)
        # not yet approved -> drain is a no-op
        self.assertEqual(drain(b, disp), [])
        self.assertEqual(len(ex.ran), 0)
        # owner approves (the inbound /aprovar) -> the NEXT drain executes it, no manual call
        b.approve(pa.action_id, _prov())
        lines = drain(b, disp)
        self.assertEqual(lines, [f"{pa.action_id} -> success"])
        self.assertEqual(list(ex.ran.values()), ["x"])
        # a second drain is a no-op (single-use)
        self.assertEqual(drain(b, disp), [])
        self.assertEqual(len(ex.ran), 1)
        self.assertTrue(reg.verify_chain())


if __name__ == "__main__":
    unittest.main()

class HoldTest(unittest.TestCase):
    def test_indeterminate_holds_target_blocks_next(self):
        good = {"version": 1, "image": "i@sha256:a", "ports": ["1:1"], "mounts": [],
                "network": "bridge", "user": "1000", "capabilities": [], "security": [],
                "entrypoint": "/init", "env_refs": [], "replace": None, "target": "host1"}
        d = Path(tempfile.mkdtemp())
        b = Broker(d / "b.json", owner_id="o1", chat_id="c1")
        reg = Registrar(d / "a.json")
        prov = Provenance("o1", "c1", "b1", "default", "s1", fresh_native=True)
        ex = FakeExec(fail=True)
        disp = Dispatcher(b, reg, ex)
        pa = b.propose({"kind": "selfhost-install", "params": {"slug": "x"}},
                       lambda k, s: good, lambda fz: "p")
        b.approve(pa.action_id, prov)
        r = disp.dispatch(pa.action_id, pa.frozen.action_hash, prov)
        self.assertEqual(r.status, "indeterminate")
        self.assertTrue(b.is_held("host1"))   # target held
        # a SECOND approved action on the same target is refused
        pa2 = b.propose({"kind": "selfhost-install", "params": {"slug": "y"}},
                        lambda k, s: good, lambda fz: "p")
        b.approve(pa2.action_id, prov)
        r2 = disp.dispatch(pa2.action_id, pa2.frozen.action_hash, prov)
        self.assertEqual(r2.status, "rejected")   # blocked by hold
