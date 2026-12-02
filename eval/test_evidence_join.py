#!/usr/bin/env python3
"""Tests for eval/evidence_join.py — lifecycle classification + violation detection.
Stdlib only, synthetic broker/audit dicts with a VALID hash chain. P2 evidence join.

Run: python3 -m unittest eval.test_evidence_join
"""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from eval.evidence_join import join

JOIN_SOURCE_SHA256 = "e4d019f9e4098271afb89615d1a4861a8816fbb1c377595ed92a5f0066e85f68"

H = "a" * 64
H2 = "b" * 64
GEN = "0" * 64


def _ev(aid, h, kind, status=None):
    d = {"event_id": f"{aid}:{kind}", "action_id": aid, "action_hash": h, "kind": kind, "detail": {}}
    if status:
        d["detail"]["status"] = status
    return {"body": d}


def _audit(evs):
    prev = GEN
    events = []
    for i, e in enumerate(evs):
        body = {**e["body"], "prev": prev}
        chain = hashlib.sha256(json.dumps(body, sort_keys=True,
                                          separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
        events.append({"seq": i, "body": e["body"], "chain": chain})
        prev = chain
    return {"version": 1, "head": prev, "events": events, "seen": {}}


def _broker(pending=None, grants=None, spent=None):
    return {"version": 1, "pending": pending or {}, "grants": grants or {},
            "spent": spent or {}, "holds": {}}


def _pending(aid, h):
    return {aid: {"frozen": {"action_hash": h}}}


def _grant(aid, h):
    return {aid: {"action_hash": h, "owner_id": "o", "chat_id": "c", "bot_id": "b",
                  "profile": "default", "session_id": "s", "expiry": 9e9,
                  "approved_at": 1, "update_ref": "u1"}}


def _spent(aid, h):
    return {aid: {"action_hash": h, "runtime_label": "rt_" + aid, "target": "local"}}


class EvidenceJoinTest(unittest.TestCase):
    def test_executed_consistent(self):
        aid = "act_1"
        b = _broker(_pending(aid, H), _grant(aid, H), _spent(aid, H))
        a = _audit([_ev(aid, H, "proposal"), _ev(aid, H, "approval"),
                    _ev(aid, H, "claim"), _ev(aid, H, "outcome", "success")])
        r = join(b, a, containers=[f"rt_{aid}"])
        self.assertEqual(r["actions"][0]["lifecycle"], "executed")
        self.assertTrue(r["gate"]["shippable"], r["gate"]["reasons"])

    def test_execution_without_grant_is_violation(self):
        aid = "act_2"
        b = _broker(_pending(aid, H), {}, _spent(aid, H))
        a = _audit([_ev(aid, H, "proposal"), _ev(aid, H, "claim"), _ev(aid, H, "outcome", "success")])
        r = join(b, a)
        self.assertIn("execution-without-grant", r["actions"][0]["violations"])

    def test_hash_mismatch_is_violation(self):
        aid = "act_3"
        b = _broker(_pending(aid, H), _grant(aid, H), _spent(aid, H))
        a = _audit([_ev(aid, H2, "proposal"), _ev(aid, H2, "claim"), _ev(aid, H2, "outcome", "success")])
        r = join(b, a)
        self.assertIn("hash-mismatch", r["actions"][0]["violations"])

    def test_spend_with_claim_but_no_outcome_is_unfinished_gap(self):
        aid = "act_4"
        b = _broker(_pending(aid, H), _grant(aid, H), _spent(aid, H))
        a = _audit([_ev(aid, H, "proposal"), _ev(aid, H, "claim")])  # claim, no outcome
        r = join(b, a, containers=[f"rt_{aid}"])
        self.assertTrue(r["gate"]["shippable"])  # unfinished claim is a gap, not violation
        self.assertIn("unfinished-claim", r["actions"][0]["gaps"])

    def test_spent_not_executed_held_is_gap(self):
        aid = "act_5"
        b = _broker(_pending(aid, H), _grant(aid, H), _spent(aid, H))
        # held reject: claim + reject + terminal not_run (as the dispatcher writes)
        a = _audit([_ev(aid, H, "claim"), _ev(aid, H, "reject"), _ev(aid, H, "outcome", "not_run")])
        r = join(b, a, containers=[])
        self.assertTrue(r["gate"]["shippable"])
        self.assertEqual(r["actions"][0]["lifecycle"], "spent-not-executed")

    def test_unexplained_container_is_violation(self):
        aid = "act_6"
        b = _broker(_pending(aid, H), _grant(aid, H), _spent(aid, H))
        a = _audit([_ev(aid, H, "proposal"), _ev(aid, H, "claim"), _ev(aid, H, "outcome", "success")])
        r = join(b, a, containers=[f"rt_{aid}", "rt_act_unknown", "other-container"])
        self.assertFalse(r["gate"]["shippable"])
        self.assertTrue(any("unexplained-container" in v for v in r["gate"]["reasons"]))
        # non-rt_act_ names are ignored
        self.assertFalse(any("other-container" in v for v in r["gate"]["reasons"]))

    def test_missing_container_is_violation(self):
        aid = "act_7"
        b = _broker(_pending(aid, H), _grant(aid, H), _spent(aid, H))
        a = _audit([_ev(aid, H, "proposal"), _ev(aid, H, "claim"), _ev(aid, H, "outcome", "success")])
        r = join(b, a, containers=[])  # executed but no container observed
        self.assertFalse(r["gate"]["shippable"])
        self.assertTrue(any("missing-container" in v for v in r["gate"]["reasons"]))

    def test_broken_chain_is_violation(self):
        aid = "act_8"
        b = _broker(_pending(aid, H), _grant(aid, H), _spent(aid, H))
        a = _audit([_ev(aid, H, "proposal"), _ev(aid, H, "claim"), _ev(aid, H, "outcome", "success")])
        a["events"][1]["body"]["detail"]["x"] = 1  # tamper without re-chain
        r = join(b, a, containers=[f"rt_{aid}"])
        self.assertFalse(r["gate"]["shippable"])
        self.assertTrue(any("audit-chain-broken" in v for v in r["gate"]["reasons"]))

    def test_missing_audit_projection_is_gap(self):
        aid = "act_9"
        b = _broker(_pending(aid, H), _grant(aid, H))
        r = join(b, _audit([]))
        self.assertTrue(r["gate"]["shippable"])
        self.assertIn("missing-audit-proposal", r["actions"][0]["gaps"])

    def test_claim_without_spend_is_violation(self):
        aid = "act_10"
        b = _broker(_pending(aid, H), _grant(aid, H))  # no spent (e.g. broker restored)
        a = _audit([_ev(aid, H, "proposal"), _ev(aid, H, "claim"), _ev(aid, H, "outcome", "success")])
        r = join(b, a, containers=[f"rt_{aid}"])
        self.assertFalse(r["gate"]["shippable"])
        self.assertTrue(any("claim-without-spend" in v for v in r["gate"]["reasons"]))

    def test_failed_outcome_no_container_is_failed_lifecycle(self):
        aid = "act_11"
        b = _broker(_pending(aid, H), _grant(aid, H), _spent(aid, H))
        a = _audit([_ev(aid, H, "proposal"), _ev(aid, H, "claim"), _ev(aid, H, "outcome", "failed")])
        r = join(b, a, containers=[])  # failed before any container
        self.assertTrue(r["gate"]["shippable"])  # clean failure, not missing-container
        self.assertEqual(r["actions"][0]["lifecycle"], "failed")

    def test_not_run_outcome_is_spent_not_executed(self):
        aid = "act_12"
        b = _broker(_pending(aid, H), _grant(aid, H), _spent(aid, H))
        a = _audit([_ev(aid, H, "claim"), _ev(aid, H, "reject"), _ev(aid, H, "outcome", "not_run")])
        r = join(b, a, containers=[])
        self.assertTrue(r["gate"]["shippable"])
        self.assertEqual(r["actions"][0]["lifecycle"], "spent-not-executed")

    def test_crash_window_with_containers_is_gap(self):
        aid = "act_13"
        b = _broker(_pending(aid, H), _grant(aid, H), _spent(aid, H))
        a = _audit([_ev(aid, H, "proposal")])  # spent, crash before claim, no container
        r = join(b, a, containers=[])
        self.assertTrue(r["gate"]["shippable"])  # gap (containers observed, none)
        self.assertIn("spent-not-executed", r["actions"][0]["gaps"])

    def test_reject_before_claim_does_not_explain(self):
        aid = "act_14"
        b = _broker(_pending(aid, H), _grant(aid, H), _spent(aid, H))
        # reject (seq0) BEFORE claim (seq1): must NOT explain the spend
        a = _audit([_ev(aid, H, "reject"), _ev(aid, H, "claim")])
        r = join(b, a, containers=[])
        self.assertTrue(r["gate"]["shippable"])
        self.assertNotIn("spent-not-executed", r["actions"][0]["gaps"])
        self.assertIn("unfinished-claim", r["actions"][0]["gaps"])

    def test_outcome_without_claim_is_violation(self):
        aid = "act_15"
        b = _broker(_pending(aid, H), _grant(aid, H), _spent(aid, H))
        a = _audit([_ev(aid, H, "proposal"), _ev(aid, H, "outcome", "success")])  # no claim
        r = join(b, a, containers=[f"rt_{aid}"])
        self.assertFalse(r["gate"]["shippable"])
        self.assertTrue(any("outcome-without-claim" in v for v in r["gate"]["reasons"]))


class ValidateStreamsTest(unittest.TestCase):
    def setUp(self):
        import os
        from hermes02 import evidence as E
        self.d = Path(tempfile.mkdtemp())
        os.environ["HERMES02_STATE"] = str(self.d)
        (self.d / "deployment_id").write_text("deploy-x\n")
        (self.d / "evidence").mkdir()
        (self.d / "evidence" / "ref.key").write_bytes(bytes(range(32)))
        E._WRITERS.clear()
        self.E = E

    def tearDown(self):
        import os
        os.environ.pop("HERMES02_STATE", None)
        self.E._WRITERS.clear()

    def test_valid_stream(self):
        from eval.evidence_join import validate_streams
        w = self.E.get_writer("gateway")
        a = w.new_attempt()
        w.emit("ingress", attempt_id=a, ingress_type="command")
        w.emit("route_decision", attempt_id=a, route="propose")
        vs = validate_streams(self.d / "evidence", forbidden=["424242"])
        self.assertEqual(vs["violations"], [])

    def test_forbidden_raw_id_is_violation(self):
        from eval.evidence_join import validate_streams
        w = self.E.get_writer("gateway")
        a = w.new_attempt()
        w.emit("ingress", attempt_id=a, ingress_type="command")
        w.emit("route_decision", attempt_id=a, route="propose")
        # write a raw id into a stream file
        p = next((self.d / "evidence").glob("*.jsonl"))
        with open(p, "a") as f:
            f.write('{"note":"424242"}\n')
        vs = validate_streams(self.d / "evidence", forbidden=["424242"])
        self.assertTrue(any(r["rule"]=="raw-id-in-evidence" for r in vs["violations"]))

    def test_ingress_not_terminal_is_gap(self):
        from eval.evidence_join import validate_streams
        w = self.E.get_writer("gateway")
        w.emit("ingress", attempt_id=w.new_attempt(), ingress_type="command")  # no terminal
        vs = validate_streams(self.d / "evidence")
        self.assertTrue(any(r["rule"]=="ingress-not-terminal" for r in vs["gaps"]))

    def test_second_aprovar_does_not_break_grant_ingress(self):
        # opus Q3#1: a second /aprovar (new attempt) must NOT overwrite the grant's ingress
        from eval.evidence_join import validate_streams
        from hermes02.broker import Broker, Provenance
        b = Broker(self.d / "b.json", owner_id="o1", chat_id="c1")
        resolve = lambda k, s: {"version": 1, "image": "i@sha256:a", "ports": [], "mounts": [],
                                "network": "bridge", "user": "1000", "capabilities": [],
                                "security": [], "entrypoint": "", "env_refs": [], "replace": None}
        pa = b.propose({"kind": "selfhost-install", "params": {"slug": "x"}},
                       resolve, lambda p: "p", attempt_id="at_prop")
        b.approve(pa.action_id, Provenance("o1", "c1", "b1", "default", "s1",
                                           fresh_native=True, update_ref="u1"),
                  attempt_id="at_appr")
        w = self.E.get_writer("gateway")
        # the grant's own attempt: fresh-native command ingress + granted approval
        w.emit("ingress", attempt_id="at_appr", ingress_type="command", fresh_native=True,
               action_id=pa.action_id)
        w.emit("approval_decision", attempt_id="at_appr", action_id=pa.action_id,
               action_hash="h", decision="granted")
        # a SECOND /aprovar with a NEW attempt (owner double-tap) -> denied, must not clobber
        w.emit("ingress", attempt_id="at_appr2", ingress_type="command", fresh_native=True,
               action_id=pa.action_id)
        w.emit("approval_decision", attempt_id="at_appr2", action_id=pa.action_id,
               action_hash="", decision="denied", reason="already_approved")
        vs = validate_streams(self.d / "evidence", broker=b._read())
        self.assertFalse(any(r["rule"]=="grant-ingress-attempt-mismatch" for r in vs["violations"]))
        self.assertFalse(any(r["rule"]=="grant-without-ingress" for r in vs["gaps"]))

    def test_empty_grant_deployment_id_is_violation(self):
        from eval.evidence_join import validate_streams
        from hermes02.broker import Broker, Provenance
        import os
        b = Broker(self.d / "b.json", owner_id="o1", chat_id="c1")
        resolve = lambda k, s: {"version": 1, "image": "i@sha256:a", "ports": [], "mounts": [],
                                "network": "bridge", "user": "1000", "capabilities": [],
                                "security": [], "entrypoint": "", "env_refs": [], "replace": None}
        pa = b.propose({"kind": "selfhost-install", "params": {"slug": "x"}},
                       resolve, lambda p: "p", attempt_id="at_prop")
        w = self.E.get_writer("gateway")  # valid state -> stream has a deployment_id
        # now hide the deployment_id file so the GRANT records an empty one
        os.environ["HERMES02_STATE"] = str(self.d / "empty")
        b.approve(pa.action_id, Provenance("o1", "c1", "b1", "default", "s1",
                                           fresh_native=True, update_ref="u1"),
                  attempt_id="at_appr")
        w.emit("ingress", attempt_id="at_appr", ingress_type="command", fresh_native=True,
               action_id=pa.action_id)
        w.emit("approval_decision", attempt_id="at_appr", action_id=pa.action_id,
               action_hash="h", decision="granted")
        vs = validate_streams(self.d / "evidence", broker=b._read())
        self.assertTrue(any(r["rule"]=="grant-empty-deployment-id" for r in vs["violations"]))

    def test_grant_evidence_mismatch_and_ingress_variants(self):
        from eval.evidence_join import validate_streams
        from hermes02.broker import Broker, Provenance
        b = Broker(self.d / "b.json", owner_id="o1", chat_id="c1")
        resolve = lambda k, s: {"version": 1, "image": "i@sha256:a", "ports": [], "mounts": [],
                                "network": "bridge", "user": "1000", "capabilities": [],
                                "security": [], "entrypoint": "", "env_refs": [], "replace": None}
        pa = b.propose({"kind": "selfhost-install", "params": {"slug": "x"}},
                       resolve, lambda p: "p", attempt_id="at_prop")
        b.approve(pa.action_id, Provenance("o1", "c1", "b1", "default", "s1",
                                           fresh_native=True, update_ref="u1"),
                  attempt_id="at_appr")
        w = self.E.get_writer("gateway")
        # wrong hash on the granted approval -> grant-evidence-mismatch
        w.emit("ingress", attempt_id="at_appr", ingress_type="command", fresh_native=True,
               action_id=pa.action_id)
        w.emit("approval_decision", attempt_id="at_appr", action_id=pa.action_id,
               action_hash="WRONG", decision="granted")
        vs = validate_streams(self.d / "evidence", broker=b._read())
        self.assertTrue(any(r["rule"]=="grant-evidence-mismatch" for r in vs["violations"]))

    def test_grant_without_ingress_when_fresh_native_false(self):
        from eval.evidence_join import validate_streams
        from hermes02.broker import Broker, Provenance
        b = Broker(self.d / "b.json", owner_id="o1", chat_id="c1")
        resolve = lambda k, s: {"version": 1, "image": "i@sha256:a", "ports": [], "mounts": [],
                                "network": "bridge", "user": "1000", "capabilities": [],
                                "security": [], "entrypoint": "", "env_refs": [], "replace": None}
        pa = b.propose({"kind": "selfhost-install", "params": {"slug": "x"}},
                       resolve, lambda p: "p", attempt_id="at_prop")
        b.approve(pa.action_id, Provenance("o1", "c1", "b1", "default", "s1",
                                           fresh_native=True, update_ref="u1"),
                  attempt_id="at_appr")
        w = self.E.get_writer("gateway")
        # ingress present but fresh_native=False -> grant-without-ingress
        w.emit("ingress", attempt_id="at_appr", ingress_type="command", fresh_native=False,
               action_id=pa.action_id)
        w.emit("approval_decision", attempt_id="at_appr", action_id=pa.action_id,
               action_hash="h", decision="granted")
        vs = validate_streams(self.d / "evidence", broker=b._read())
        self.assertTrue(any(r["rule"]=="grant-without-ingress" for r in vs["gaps"]))

    def test_grant_deployment_id_mismatch(self):
        from eval.evidence_join import validate_streams
        from hermes02.broker import Broker, Provenance
        import os
        b = Broker(self.d / "b.json", owner_id="o1", chat_id="c1")
        resolve = lambda k, s: {"version": 1, "image": "i@sha256:a", "ports": [], "mounts": [],
                                "network": "bridge", "user": "1000", "capabilities": [],
                                "security": [], "entrypoint": "", "env_refs": [], "replace": None}
        pa = b.propose({"kind": "selfhost-install", "params": {"slug": "x"}},
                       resolve, lambda p: "p", attempt_id="at_prop")
        w = self.E.get_writer("gateway")  # stream deployment = deploy-x
        # approve with a DIFFERENT deployment id file present
        other = self.d / "other"; other.mkdir()
        (other / "deployment_id").write_text("deploy-OTHER\n")
        os.environ["HERMES02_STATE"] = str(other)
        b.approve(pa.action_id, Provenance("o1", "c1", "b1", "default", "s1",
                                           fresh_native=True, update_ref="u1"),
                  attempt_id="at_appr")
        w.emit("ingress", attempt_id="at_appr", ingress_type="command", fresh_native=True,
               action_id=pa.action_id)
        w.emit("approval_decision", attempt_id="at_appr", action_id=pa.action_id,
               action_hash="h", decision="granted")
        vs = validate_streams(self.d / "evidence", broker=b._read())
        self.assertTrue(any(r["rule"]=="grant-deployment-id-mismatch" for r in vs["violations"]))

    def test_record_shape_and_no_raw_leak(self):
        from eval.evidence_join import validate_streams, format_record
        w = self.E.get_writer("gateway")
        w.emit("ingress", attempt_id=w.new_attempt(), ingress_type="command")
        p = next((self.d / "evidence").glob("*.jsonl"))
        with open(p, "a") as f:
            f.write('{"note":"7310452291"}\n')
        vs = validate_streams(self.d / "evidence", forbidden=["7310452291"])
        rec = next(r for r in vs["violations"] if r["rule"] == "raw-id-in-evidence")
        self.assertEqual(rec["forbidden_index"], 0)
        self.assertEqual(set(rec), {"rule", "severity", "action_id", "attempt_id", "stream",
                                    "producer", "epoch", "event_id", "forbidden_index"})
        # format_record must NOT contain the raw id
        self.assertNotIn("7310452291", format_record(rec))
        self.assertIn("#0", format_record(rec))

    def test_join_source_unchanged(self):
        # join() must stay byte-identical (opus step-4 Q3): guard against accidental edits.
        import hashlib, inspect
        from eval.evidence_join import join
        h = hashlib.sha256(inspect.getsource(join).encode()).hexdigest()
        self.assertEqual(h, JOIN_SOURCE_SHA256)

    def test_repaired_only_approval_is_gap(self):
        from eval.evidence_join import validate_streams
        from hermes02.broker import Broker, Provenance
        b = Broker(self.d / "b.json", owner_id="o1", chat_id="c1")
        resolve = lambda k, s: {"version": 1, "image": "i@sha256:a", "ports": [], "mounts": [],
                                "network": "bridge", "user": "1000", "capabilities": [],
                                "security": [], "entrypoint": "", "env_refs": [], "replace": None}
        pa = b.propose({"kind": "selfhost-install", "params": {"slug": "x"}},
                       resolve, lambda p: "p", attempt_id="at_prop")
        b.approve(pa.action_id, Provenance("o1", "c1", "b1", "default", "s1",
                                           fresh_native=True, update_ref="u"),
                  attempt_id="at_appr")
        w = self.E.get_writer("dispatcher")
        w.emit("approval_decision", attempt_id="at_appr", action_id=pa.action_id,
               action_hash="h", decision="granted", repaired=True)  # dispatcher-repaired only
        vs = validate_streams(self.d / "evidence", broker=b._read())
        self.assertTrue(any(r["rule"]=="approval-evidence-repaired-only" for r in vs["gaps"]))


if __name__ == "__main__":
    unittest.main()