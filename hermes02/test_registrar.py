#!/usr/bin/env python3
"""Tests for hermes02/registrar.py — append-only tamper-evident audit (HERMES-02 step 4).
Stdlib only, temp store.

Run: python3 -m unittest hermes02.test_registrar
"""
import json
import tempfile
import unittest
from pathlib import Path

from hermes02.registrar import Registrar, AuditEvent

_H = "a" * 64


class RegistrarTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()) / "audit.json"
        self.r = Registrar(self.tmp)

    def test_append_and_idempotent(self):
        self.assertTrue(self.r.append(AuditEvent("e1", "act1", _H, "proposal", {"d": 1})))
        # same event_id -> no-op
        self.assertFalse(self.r.append(AuditEvent("e1", "act1", _H, "proposal", {"d": 1})))
        self.assertEqual(len(self.r.events_for("act1")), 1)

    def test_chain_valid(self):
        self.r.append(AuditEvent("e1", "act1", _H, "proposal", {}))
        self.r.append(AuditEvent("e2", "act1", _H, "approval", {}))
        self.r.append(AuditEvent("e3", "act1", _H, "claim", {}))
        self.assertTrue(self.r.verify_chain())

    def test_tamper_detected(self):
        self.r.append(AuditEvent("e1", "act1", _H, "approval", {"owner": "o1"}))
        data = json.loads(self.tmp.read_text())
        data["events"][0]["body"]["detail"]["owner"] = "attacker"
        self.tmp.write_text(json.dumps(data))
        self.assertFalse(self.r.verify_chain())

    def test_truncation_detected(self):
        for i in range(3):
            self.r.append(AuditEvent(f"e{i}", "act1", _H, "proposal", {}))
        data = json.loads(self.tmp.read_text())
        data["events"] = data["events"][:-1]   # drop the tail
        self.tmp.write_text(json.dumps(data))
        self.assertFalse(self.r.verify_chain())   # stored head no longer matches

    def test_bad_kind_rejected(self):
        with self.assertRaises(ValueError):
            self.r.append(AuditEvent("e1", "act1", _H, "bogus", {}))

    def test_durable_across_restart(self):
        self.r.append(AuditEvent("e1", "act1", _H, "proposal", {}))
        r2 = Registrar(self.tmp)
        self.assertTrue(r2.verify_chain())
        self.assertEqual(len(r2.events_for("act1")), 1)


if __name__ == "__main__":
    unittest.main()