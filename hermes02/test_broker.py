#!/usr/bin/env python3
"""Tests for hermes02/broker.py — hash-bound single-use approval (HERMES-02 step 2, B3).
Stdlib only, temp store. Covers the senior review's attack traces at the broker layer.

Run: python3 -m unittest hermes02.test_broker
"""
import tempfile
import unittest
from pathlib import Path

from hermes02.broker import Broker, BrokerError, Provenance
from hermes02.actions import AdmissionError

_RESOLVE = lambda k, s: {"version": 1, "image": "img@sha256:abc", "ports": ["8096:8096"],
                         "mounts": ["/srv:/config"], "network": "bridge", "user": "1000",
                         "capabilities": [], "security": [], "entrypoint": "/init",
                         "env_refs": [], "replace": None}
_RENDER = lambda pa: f"Instalar {pa.frozen.slug}: {pa.frozen.manifest}"


def _owner(session="sess1", fresh=True):
    return Provenance("owner1", "chat1", "bot1", "default", session, fresh_native=fresh, update_ref="u1")


class BrokerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()) / "broker.json"
        self.b = Broker(self.tmp, owner_id="owner1", chat_id="chat1")

    def _propose(self, slug="jellyfin"):
        return self.b.propose({"kind": "selfhost-install", "params": {"slug": slug}},
                              _RESOLVE, _RENDER, attempt_id="at_propose")


    def test_happy_path_single_use(self):
        pa = self._propose()
        self.b.approve(pa.action_id, _owner(), attempt_id="at_approve")
        fz = self.b.claim(pa.action_id, pa.frozen.action_hash, _owner())
        self.assertEqual(fz.slug, "jellyfin")
        # replay blocked
        with self.assertRaises(BrokerError):
            self.b.claim(pa.action_id, pa.frozen.action_hash, _owner())

    def test_reject_non_fresh_approval(self):
        pa = self._propose()
        with self.assertRaises(BrokerError):
            self.b.approve(pa.action_id, _owner(fresh=False), attempt_id="at_approve")

    def test_reject_approve_without_pending(self):
        with self.assertRaises(BrokerError):
            self.b.approve("act_nonexistent", _owner())

    def test_reject_claim_without_grant(self):
        pa = self._propose()
        with self.assertRaises(BrokerError):
            self.b.claim(pa.action_id, pa.frozen.action_hash, _owner())

    def test_reject_hash_drift(self):
        pa = self._propose()
        self.b.approve(pa.action_id, _owner(), attempt_id="at_approve")
        with self.assertRaises(BrokerError):
            self.b.claim(pa.action_id, "deadbeef", _owner())

    def test_reject_provenance_mismatch(self):
        pa = self._propose()
        self.b.approve(pa.action_id, _owner(), attempt_id="at_approve")
        with self.assertRaises(BrokerError):
            self.b.claim(pa.action_id, pa.frozen.action_hash, _owner(session="OTHER"))

    def test_reject_b1_illegal_request_through_propose(self):
        # the model cannot smuggle a command/override; propose fails admission
        for bad in ({"kind": "shell", "params": {"cmd": "rm -rf /"}},
                    {"kind": "selfhost-install", "params": {"slug": "x;rm"}},
                    {"kind": "selfhost-install", "params": {"slug": "x", "privileged": True}}):
            with self.assertRaises(AdmissionError):
                self.b.propose(bad, _RESOLVE, _RENDER)

    def test_durable_across_restart(self):
        pa = self._propose()
        self.b.approve(pa.action_id, _owner(), attempt_id="at_approve")
        # new instance on same file sees the grant; spent persists
        b2 = Broker(self.tmp, owner_id="owner1", chat_id="chat1")
        fz = b2.claim(pa.action_id, pa.frozen.action_hash, _owner())
        self.assertEqual(fz.slug, "jellyfin")
        b3 = Broker(self.tmp, owner_id="owner1", chat_id="chat1")
        with self.assertRaises(BrokerError):
            b3.claim(pa.action_id, pa.frozen.action_hash, _owner())  # spent persisted

    def test_granted_actions_lists_approved_unspent(self):
        # the dispatcher's queue: an approved, unspent grant is listed with its provenance
        pa = self._propose()
        self.b.approve(pa.action_id, _owner(), attempt_id="at_approve")
        g = self.b.granted_actions()
        self.assertEqual(len(g), 1)
        self.assertEqual(g[0]["action_id"], pa.action_id)
        self.assertEqual(g[0]["action_hash"], pa.frozen.action_hash)
        self.assertEqual((g[0]["owner_id"], g[0]["chat_id"], g[0]["session_id"]),
                         ("owner1", "chat1", "sess1"))

    def test_granted_actions_excludes_unspent_and_spent(self):
        # a proposed-but-unapproved action is NOT queued
        pa = self._propose()
        self.assertEqual(self.b.granted_actions(), [])
        # after approval it IS queued; after claim (spent) it is NOT
        self.b.approve(pa.action_id, _owner(), attempt_id="at_approve")
        self.assertEqual(len(self.b.granted_actions()), 1)
        self.b.claim(pa.action_id, pa.frozen.action_hash, _owner())
        self.assertEqual(self.b.granted_actions(), [])

    def test_granted_actions_fail_closed_on_config_change(self):
        # a grant must not survive an owner/chat reconfiguration
        pa = self._propose()
        self.b.approve(pa.action_id, _owner(), attempt_id="at_approve")
        b2 = Broker(self.tmp, owner_id="DIFFERENT", chat_id="DIFFERENT")
        self.assertEqual(b2.granted_actions(), [])

    def test_grant_without_attempt_id_not_executable(self):
        # opus step-3: no execution without an evidence attempt to join against
        pa = self._propose()
        self.b.approve(pa.action_id, _owner(), attempt_id="")   # empty attempt
        self.assertEqual(self.b.granted_actions(), [])

    def test_attempt_id_persisted_through_pending_grant_spent(self):
        pa = self._propose()
        self.b.approve(pa.action_id, _owner(), attempt_id="at_approve")
        g = self.b.granted_actions()[0]
        self.assertEqual(g["attempt_id"], "at_approve")
        self.b.claim(pa.action_id, pa.frozen.action_hash, _owner())
        spent = self.b.spent_actions()
        self.assertEqual(spent[0]["attempt_id"], "at_approve")


if __name__ == "__main__":
    unittest.main()

class ConcurrencyTest(unittest.TestCase):
    def test_single_use_atomic_under_concurrency(self):
        import threading
        good = {"version": 1, "image": "i@sha256:a", "ports": ["1:1"], "mounts": [],
                "network": "bridge", "user": "1000", "capabilities": [], "security": [],
                "entrypoint": "/init", "env_refs": [], "replace": None}
        tmp = Path(tempfile.mkdtemp()) / "b.json"
        b = Broker(tmp, owner_id="o1", chat_id="c1")
        prov = Provenance("o1", "c1", "b1", "default", "s1", fresh_native=True, update_ref="u")
        pa = b.propose({"kind": "selfhost-install", "params": {"slug": "x"}},
                       lambda k, s: good, lambda fz: "p")
        b.approve(pa.action_id, prov)
        ok, bad = [], []
        def worker():
            try:
                b.claim(pa.action_id, pa.frozen.action_hash, prov); ok.append(1)
            except BrokerError:
                bad.append(1)
        ts = [threading.Thread(target=worker) for _ in range(8)]
        [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual(len(ok), 1)   # exactly one claim wins
        self.assertEqual(len(bad), 7)

    def test_forged_provenance_rejected(self):
        good = {"version": 1, "image": "i@sha256:a", "ports": ["1:1"], "mounts": [],
                "network": "bridge", "user": "1000", "capabilities": [], "security": [],
                "entrypoint": "/init", "env_refs": [], "replace": None}
        tmp = Path(tempfile.mkdtemp()) / "b.json"
        b = Broker(tmp, owner_id="realowner", chat_id="realchat")
        pa = b.propose({"kind": "selfhost-install", "params": {"slug": "x"}},
                       lambda k, s: good, lambda fz: "p")
        # attacker forges a Provenance with fresh_native=True but wrong owner/chat
        forged = Provenance("attacker", "otherchat", "b1", "default", "s1", fresh_native=True)
        with self.assertRaises(BrokerError):
            b.approve(pa.action_id, forged)
