#!/usr/bin/env python3
"""Tests for hermes02/evidence.py (opus P2 step 3). Stdlib only, temp state dir.

Run: python3 -m unittest hermes02.test_evidence
"""
import json
import os
import tempfile
import unittest
from pathlib import Path

from hermes02 import evidence as E


class EvidenceTest(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        os.environ["HERMES02_STATE"] = str(self.d)
        (self.d / "deployment_id").write_text("deploy-abc\n")
        (self.d / "evidence").mkdir()
        (self.d / "evidence" / "ref.key").write_bytes(bytes(range(32)))
        E._WRITERS.clear()

    def tearDown(self):
        os.environ.pop("HERMES02_STATE", None)
        E._WRITERS.clear()

    def test_envelope_and_seq_contiguity(self):
        w = E.get_writer("gateway")
        a = w.new_attempt()
        w.emit("ingress", attempt_id=a, ingress_type="command")
        w.emit("route_decision", attempt_id=a, route="propose")
        recs = E.load_streams(self.d / "evidence")[0]["records"]
        self.assertEqual(recs[0]["kind"], "stream_open")
        self.assertEqual(recs[0]["producer_seq"], 0)
        self.assertEqual([r["producer_seq"] for r in recs], list(range(len(recs))))
        for r in recs:
            self.assertEqual(r["schema"], E.SCHEMA)
            self.assertEqual(r["deployment_id"], "deploy-abc")
            self.assertIn("ref_key_id", r)

    def test_ref_deterministic_and_kind_scoped(self):
        w = E.get_writer("gateway")
        self.assertEqual(w.ref("update", "t:1:2"), w.ref("update", "t:1:2"))
        self.assertNotEqual(w.ref("update", "t:1:2"), w.ref("sender", "t:1:2"))
        # changes with the key
        (self.d / "evidence" / "ref.key").write_bytes(bytes(range(1, 33)))
        E._WRITERS.clear()
        w2 = E.get_writer("gateway")
        self.assertNotEqual(w.ref("update", "t:1:2"), w2.ref("update", "t:1:2"))

    def test_no_raw_ids_in_bytes(self):
        w = E.get_writer("gateway")
        a = w.attempt_for_turn("secret-turn")
        w.emit("ingress", attempt_id=a, sender_ref=w.ref("sender", "424242"))
        blob = b"".join(p.read_bytes() for p in (self.d / "evidence").glob("*.jsonl"))
        self.assertNotIn(b"424242", blob)
        self.assertNotIn(b"secret-turn", blob)

    def test_same_process_reemit_is_noop(self):
        w = E.get_writer("gateway")
        a = w.new_attempt()
        w.emit("ingress", attempt_id=a, ingress_type="command")
        n1 = len(E.load_streams(self.d / "evidence")[0]["records"])
        w.emit("ingress", attempt_id=a, ingress_type="command")  # same event_id
        n2 = len(E.load_streams(self.d / "evidence")[0]["records"])
        self.assertEqual(n1, n2)

    def test_fail_closed_without_deployment_id(self):
        os.environ["HERMES02_STATE"] = str(self.d / "nope")
        with self.assertRaises(E.EvidenceUnavailable):
            E.get_writer("gateway")

    def test_fail_closed_without_key(self):
        (self.d / "evidence" / "ref.key").unlink()
        with self.assertRaises(E.EvidenceUnavailable):
            E.get_writer("gateway")

    def test_torn_tail_tolerated(self):
        w = E.get_writer("gateway")
        w.emit("ingress", attempt_id=w.new_attempt(), ingress_type="command")
        p = next((self.d / "evidence").glob("*.jsonl"))
        with open(p, "a") as f:
            f.write('{"schema":"hermes02_evidence.v1","kind":')  # torn
        streams = E.load_streams(self.d / "evidence")
        self.assertTrue(streams[0]["torn_tail"])
        self.assertGreaterEqual(len(streams[0]["records"]), 2)  # stream_open + ingress

    def test_repair_projections_idempotent(self):
        # a broker with a pending + grant missing their evidence events
        from hermes02.broker import Broker, Provenance
        b = Broker(self.d / "broker.json", owner_id="o1", chat_id="c1")
        resolve = lambda k, s: {"version": 1, "image": "i@sha256:a", "ports": [], "mounts": [],
                                "network": "bridge", "user": "1000", "capabilities": [],
                                "security": [], "entrypoint": "", "env_refs": [], "replace": None}
        pa = b.propose({"kind": "selfhost-install", "params": {"slug": "x"}},
                       resolve, lambda p: "p", attempt_id="at_prop")
        b.approve(pa.action_id, Provenance("o1", "c1", "b1", "default", "s1",
                                           fresh_native=True, update_ref="u"),
                  attempt_id="at_appr")
        w = E.get_writer("gateway")
        existing = E.existing_event_ids(w.dir)
        n = E.repair_projections(b, w, existing)
        self.assertEqual(n, 2)                          # proposal + approval
        n2 = E.repair_projections(b, w, E.existing_event_ids(w.dir))
        self.assertEqual(n2, 0)                         # rerun emits 0
        # event_id equals a direct emit's (producer-scoped)
        direct = "ev_" + __import__("hashlib").sha256(
            f"deploy-abc|gateway|proposal|{pa.action_id}".encode()).hexdigest()[:32]
        self.assertIn(direct, E.existing_event_ids(w.dir))

    def test_repair_does_not_reemit_gateway_events(self):
        # opus #2: a proposal the GATEWAY already wrote must NOT be re-emitted by the dispatcher
        from hermes02.broker import Broker, Provenance
        b = Broker(self.d / "broker.json", owner_id="o1", chat_id="c1")
        resolve = lambda k, s: {"version": 1, "image": "i@sha256:a", "ports": [], "mounts": [],
                                "network": "bridge", "user": "1000", "capabilities": [],
                                "security": [], "entrypoint": "", "env_refs": [], "replace": None}
        pa = b.propose({"kind": "selfhost-install", "params": {"slug": "x"}},
                       resolve, lambda p: "p", attempt_id="at_prop")
        b.approve(pa.action_id, Provenance("o1", "c1", "b1", "default", "s1",
                                           fresh_native=True, update_ref="u"),
                  attempt_id="at_appr")
        gw = E.get_writer("gateway")
        gw.emit("proposal", attempt_id="at_prop", action_id=pa.action_id, action_hash="h")
        gw.emit("approval_decision", attempt_id="at_appr", action_id=pa.action_id,
                action_hash="h", decision="granted")
        E._WRITERS.clear()
        disp = E.get_writer("dispatcher")
        n = E.repair_projections(b, disp, E.existing_event_ids(disp.dir))
        self.assertEqual(n, 0)                          # gateway already wrote both


if __name__ == "__main__":
    unittest.main()