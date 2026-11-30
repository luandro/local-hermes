#!/usr/bin/env python3
"""Tests for hermes02/adapter.py — single-bot propose/approve wiring.
Stdlib only, temp broker/registrar via monkeypatched paths. HERMES-02 adapter.

Run: python3 -m unittest hermes02.test_adapter
"""
import json
import tempfile
import unittest
from pathlib import Path

from hermes02 import adapter as A


class AdapterTest(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        A.BROKER_PATH = self.d / "broker.json"
        A.REGISTRAR_PATH = self.d / "audit.json"
        A.OWNER_ID = "owner1"
        A.CHAT_ID = "chat1"
        A.BOT_ID = "bot1"
        # fake catalog
        cat = self.d / "catalog.min.json"
        cat.write_text(json.dumps({"services": [
            {"slug": "jellyfin", "image": "lscr.io/linuxserver/jellyfin@sha256:abc",
             "ports": ["8096:8096"], "mounts": ["/srv:/config"], "target": "local"}]}))
        self._orig_resolve = A._resolve_manifest
        A._resolve_manifest = lambda k, s: {
            "version": 1, "image": "img@sha256:abc", "ports": ["8096:8096"],
            "mounts": [], "network": "bridge", "user": "1000", "capabilities": [],
            "security": [], "entrypoint": "/i", "env_refs": [], "replace": None,
            "target": "local"}

    def tearDown(self):
        A._resolve_manifest = self._orig_resolve

    def test_propose_blocks_and_approves_by_action_id(self):
        out = A.on_pre_llm_call(user_message="instala jellyfin pra mim")
        self.assertEqual(out["action"], "block")
        self.assertIn("/aprovar act_", out["message"])
        aid = out["message"].split("/aprovar ")[1].split("\n")[0].strip()
        # model text (no fresh_native, no owner ctx) cannot approve -> returns Não aprovei
        res0 = A.on_aprovar(aid, user_message="x")  # fresh_native missing -> BrokerError caught
        self.assertIn("Não aprovei", res0)
        # owner's fresh native message approves
        res = A.on_aprovar(aid, owner_id="owner1", chat_id="chat1", bot_id="bot1",
                           profile="default", session_id="s1", fresh_native=True)
        self.assertIn("Aprovado", res)

    def test_bare_slug_cannot_approve(self):
        # a bare slug is not an action_id -> no pending -> rejected
        res = A.on_aprovar("jellyfin", owner_id="owner1", chat_id="chat1", bot_id="bot1",
                           profile="default", session_id="s1", fresh_native=True)
        self.assertIn("Não aprovei", res)

    def test_pre_tool_call_blocks_install(self):
        out = A.on_pre_tool_call("shell", {"command": "selfhost-install jellyfin"})
        self.assertEqual(out["action"], "block")


if __name__ == "__main__":
    unittest.main()