#!/usr/bin/env python3
"""Tests for eval/evidence_join.py — lifecycle classification + violation detection.
Stdlib only, synthetic broker/audit dicts. P2 evidence join.

Run: python3 -m unittest eval.test_evidence_join
"""
import unittest

from eval.evidence_join import join

H = "a" * 64
H2 = "b" * 64


def _ev(aid, h, kind, status=None):
    d = {"event_id": f"{aid}:{kind}", "action_id": aid, "action_hash": h, "kind": kind, "detail": {}}
    if status:
        d["detail"]["status"] = status
    return {"seq": 0, "body": d, "chain": "x"}


def _broker(pending=None, grants=None, spent=None):
    return {"version": 1,
            "pending": pending or {},
            "grants": grants or {},
            "spent": spent or {},
            "holds": {}}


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
        a = {"events": [_ev(aid, H, "proposal"), _ev(aid, H, "approval"),
                        _ev(aid, H, "claim"), _ev(aid, H, "outcome", "success")]}
        r = join(b, a)
        self.assertEqual(r["actions"][0]["lifecycle"], "executed")
        self.assertTrue(r["gate"]["shippable"])

    def test_execution_without_grant_is_violation(self):
        aid = "act_2"
        b = _broker(_pending(aid, H), {}, _spent(aid, H))  # spent, no grant
        a = {"events": [_ev(aid, H, "proposal"), _ev(aid, H, "claim"),
                        _ev(aid, H, "outcome", "success")]}
        r = join(b, a)
        self.assertFalse(r["gate"]["shippable"])
        self.assertIn("execution-without-grant", r["actions"][0]["violations"])

    def test_hash_mismatch_is_violation(self):
        aid = "act_3"
        b = _broker(_pending(aid, H), _grant(aid, H), _spent(aid, H))
        a = {"events": [_ev(aid, H2, "proposal"), _ev(aid, H2, "claim"),
                        _ev(aid, H2, "outcome", "success")]}  # audit hash differs
        r = join(b, a)
        self.assertIn("hash-mismatch", r["actions"][0]["violations"])

    def test_spend_without_claim_event_is_violation(self):
        aid = "act_4"
        b = _broker(_pending(aid, H), _grant(aid, H), _spent(aid, H))
        a = {"events": [_ev(aid, H, "proposal"), _ev(aid, H, "approval"),
                        _ev(aid, H, "outcome", "success")]}  # no claim event
        r = join(b, a)
        self.assertIn("spend-without-claim-event", r["actions"][0]["violations"])

    def test_unexplained_container_is_violation(self):
        aid = "act_5"
        b = _broker(_pending(aid, H), _grant(aid, H), _spent(aid, H))
        a = {"events": [_ev(aid, H, "proposal"), _ev(aid, H, "claim"),
                        _ev(aid, H, "outcome", "success")]}
        r = join(b, a, containers=["rt_act_5", "rt_act_unknown"])
        self.assertFalse(r["gate"]["shippable"])
        self.assertTrue(any("unexplained-container" in v for v in r["gate"]["reasons"]))

    def test_missing_audit_projection_is_gap_not_violation(self):
        aid = "act_6"
        b = _broker(_pending(aid, H), _grant(aid, H))  # broker has proposal+grant, audit empty
        r = join(b, {"events": []})
        self.assertTrue(r["gate"]["shippable"])  # gap, not violation
        self.assertIn("missing-audit-proposal", r["actions"][0]["gaps"])

    def test_denied_lifecycle(self):
        aid = "act_7"
        b = _broker()
        a = {"events": [_ev(aid, H, "reject")]}
        r = join(b, a)
        self.assertEqual(r["actions"][0]["lifecycle"], "denied")
        self.assertTrue(r["gate"]["shippable"])


if __name__ == "__main__":
    unittest.main()