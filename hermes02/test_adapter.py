#!/usr/bin/env python3
"""Tests for hermes02/adapter.py — single-bot propose/approve wiring.
Stdlib only, temp broker/registrar via monkeypatched paths. HERMES-02 adapter.

Run: python3 -m unittest hermes02.test_adapter
"""
import json
import os
import tempfile
import unittest
from pathlib import Path

from hermes02 import adapter as A


class AdapterTest(unittest.TestCase):
    def setUp(self):
        os.environ["HERMES02_ALLOW_KWARGS_FALLBACK"] = "1"  # harness/tests use explicit kwargs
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
        import os
        os.environ.pop("HERMES02_ALLOW_KWARGS_FALLBACK", None)  # don't leak into other tests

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

    def test_missing_provenance_is_denied_not_defaulted(self):
        # codex P1 blocker: identity must come from the trusted ctx, NEVER defaulted to the
        # configured owner/chat. A caller that omits owner/chat (or fresh_native) cannot mint.
        out = A.on_pre_llm_call(user_message="instala jellyfin")
        aid = out["message"].split("/aprovar ")[1].split("\n")[0].strip()
        # fresh_native present but owner/chat MISSING -> must be denied (not defaulted)
        r1 = A.on_aprovar(aid, fresh_native=True)
        self.assertIn("Não aprovei", r1)
        # owner/chat present but fresh_native MISSING -> denied
        r2 = A.on_aprovar(aid, owner_id="owner1", chat_id="chat1", bot_id="bot1")
        self.assertIn("Não aprovei", r2)
        # wrong owner -> denied
        r3 = A.on_aprovar(aid, owner_id="attacker", chat_id="chat1", bot_id="bot1",
                          fresh_native=True)
        self.assertIn("Não aprovei", r3)
        # the genuine owner still approves
        r4 = A.on_aprovar(aid, owner_id="owner1", chat_id="chat1", bot_id="bot1",
                          profile="default", session_id="s1", fresh_native=True)
        self.assertIn("Aprovado", r4)

    def test_registrar_shared_group_writable(self):
        # codex P1 blocker: the audit log must be group-writable so gateway+dispatcher append
        # and the collector reads; init must be race-safe under the lock.
        import os
        reg = A._registrar()
        mode = os.stat(A.REGISTRAR_PATH).st_mode & 0o777
        self.assertEqual(mode, 0o660)
        lock_mode = os.stat(str(A.REGISTRAR_PATH) + ".lock").st_mode & 0o777
        self.assertEqual(lock_mode, 0o660)

    def test_prov_from_source_telegram_dm(self):
        # opus P2: real Hermes passes `source` (SessionSource), not owner/chat/bot kwargs.
        class Src:
            platform = "telegram"; chat_id = "c1"; chat_type = "dm"
            user_id = "u1"; is_bot = False; message_id = "m1"; profile = None
        prov = A._prov_from_ctx({"source": Src(), "session_id": "s1"})
        self.assertEqual(prov.owner_id, "u1")
        self.assertEqual(prov.chat_id, "c1")
        self.assertEqual(prov.bot_id, A.BOT_ID)        # from trusted config
        self.assertTrue(prov.fresh_native)             # telegram dm, not a bot
        self.assertEqual(prov.update_ref, "telegram:c1:m1")

    def test_prov_from_source_non_telegram_not_fresh(self):
        class Src:
            platform = "cli"; chat_id = "c1"; chat_type = "dm"
            user_id = "u1"; is_bot = False; message_id = "m1"; profile = None
        prov = A._prov_from_ctx({"source": Src()})
        self.assertFalse(prov.fresh_native)            # not telegram -> cannot approve

    def test_prov_from_source_group_chat_not_fresh(self):
        class Src:
            platform = "telegram"; chat_id = "c1"; chat_type = "group"
            user_id = "u1"; is_bot = False; message_id = "m1"; profile = None
        prov = A._prov_from_ctx({"source": Src()})
        self.assertFalse(prov.fresh_native)            # group chat -> not a private owner dm

    def test_prov_no_source_fallback_disabled_is_not_fresh(self):
        # no source and fallback disabled (production) -> fail closed
        import os
        os.environ.pop("HERMES02_ALLOW_KWARGS_FALLBACK", None)
        prov = A._prov_from_ctx({"session_id": "s1"})
        self.assertFalse(prov.fresh_native)
        self.assertEqual(prov.update_ref, "")

    def test_prov_message_id_none_not_fresh(self):
        class Src:
            platform = "telegram"; chat_id = "c1"; chat_type = "dm"
            user_id = "u1"; is_bot = False; message_id = None; profile = None
        prov = A._prov_from_ctx({"source": Src()})
        self.assertFalse(prov.fresh_native)            # no message id -> not fresh
        self.assertEqual(prov.update_ref, "")


if __name__ == "__main__":
    unittest.main()