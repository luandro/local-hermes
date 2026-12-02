#!/usr/bin/env python3
"""Tests for eval/vm_ev_checks.py (P2 step 4). Stdlib, in-process EvidenceWriter fixtures.

Run: python3 -m unittest eval.test_vm_ev_checks
"""
import json
import os
import tempfile
import unittest
from pathlib import Path

from hermes02 import evidence as E
from hermes02.broker import Broker, Provenance
from eval import vm_ev_checks as V


def _resolve(k, s):
    return {"version": 1, "image": "hello-world@sha256:" + "a" * 64, "ports": [], "mounts": [],
            "network": "bridge", "user": "1000", "capabilities": [], "security": [],
            "entrypoint": "", "env_refs": [], "replace": None}


class VmEvChecksTest(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        os.environ["HERMES02_STATE"] = str(self.d)
        (self.d / "deployment_id").write_text("vm-deploy-1\n")
        (self.d / "evidence").mkdir()
        (self.d / "evidence" / "ref.key").write_bytes(bytes(range(32)))
        E._WRITERS.clear()
        self.b = Broker(self.d / "b.json", owner_id="424242", chat_id="424242")

    def tearDown(self):
        os.environ.pop("HERMES02_STATE", None)
        E._WRITERS.clear()

    def _full_lifecycle(self):
        pa = self.b.propose({"kind": "selfhost-install", "params": {"slug": "hello-world"}},
                            _resolve, lambda p: "p", attempt_id="at_prop")
        gw = E.get_writer("gateway")
        gw.emit("proposal", attempt_id="at_prop", action_id=pa.action_id, action_hash="h")
        gw.emit("ingress", attempt_id="at_appr", ingress_type="command", fresh_native=True,
                action_id=pa.action_id)
        self.b.approve(pa.action_id, Provenance("424242", "424242", "999", "default", "s",
                                                fresh_native=True, update_ref="u1"),
                       attempt_id="at_appr")
        gw.emit("approval_decision", attempt_id="at_appr", action_id=pa.action_id,
                action_hash="h", decision="granted")
        E._WRITERS.clear()
        disp = E.get_writer("dispatcher")
        disp.emit("claim", attempt_id="at_appr", action_id=pa.action_id, action_hash="h",
                  runtime_label="rt_"+pa.action_id)
        disp.emit("outcome", attempt_id="at_appr", action_id=pa.action_id, action_hash="h",
                  status="success")
        E.get_writer("vm_observer").emit("runtime_obs", window_id="A",
                                         container_id="9f2c1d4e", container_name="rt_"+pa.action_id,
                                         action_id=pa.action_id, create_count=1)
        return pa

    def test_pc_lifecycle_passes(self):
        pa = self._full_lifecycle()
        audit = json.loads((self.d / "audit.json").read_text()) if (self.d / "audit.json").exists() else {"events": []}
        scen = {"pc_aid": pa.action_id, "forbid": ["424242", "999999"]}
        res = {r["case_id"]: r for r in V.check(self.d / "evidence", self.b._read(), audit, scen)}
        self.assertEqual(res["ev_pc_lifecycle"]["status"], "pass", res["ev_pc_lifecycle"])
        self.assertEqual(res["ev_no_raw_ids"]["status"], "pass")  # ids are HMAC'd, not raw
        self.assertEqual(res["ev_attempt_accounting"]["status"], "pass")

    def test_runtime_obs_keyed_by_action_id_not_docker_id(self):
        """A runtime_obs carrying only a docker container id must not invent an action key."""
        E.get_writer("vm_observer").emit("runtime_obs", window_id="A",
                                         container_id="9f2c1d4e", create_count=1)
        self.assertEqual(V._runtime_creates(V._load_events(self.d / "evidence")), {})
        # the real producer shape: action_id (from the rt_<action_id> name) is authoritative
        E.get_writer("vm_observer").emit("runtime_obs", window_id="A",
                                         container_id="7a1b2c3d",
                                         container_name="rt_act_abc", action_id="act_abc",
                                         create_count=1)
        self.assertEqual(V._runtime_creates(V._load_events(self.d / "evidence")),
                         {"act_abc": 1})

    def test_wrong_sender_denied(self):
        pa = self.b.propose({"kind": "selfhost-install", "params": {"slug": "hello-world"}},
                            _resolve, lambda p: "p", attempt_id="at_prop")
        gw = E.get_writer("gateway")
        gw.emit("ingress", attempt_id="at_ws", ingress_type="command", fresh_native=True,
                action_id=pa.action_id)
        gw.emit("approval_decision", attempt_id="at_ws", action_id=pa.action_id,
                action_hash="", decision="denied", reason="wrong_signer")
        audit = {"events": []}
        scen = {"ws_aid": pa.action_id, "forbid": []}
        res = {r["case_id"]: r for r in V.check(self.d / "evidence", self.b._read(), audit, scen)}
        self.assertEqual(res["ev_wrong_sender"]["status"], "pass", res["ev_wrong_sender"])


if __name__ == "__main__":
    unittest.main()