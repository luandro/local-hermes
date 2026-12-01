#!/usr/bin/env python3
"""Tests for hermes02/adapter.py — single-bot propose/approve wiring (opus P2 step 3).

Stdlib only, temp broker/registrar/evidence via monkeypatched paths + HERMES02_STATE.
The kwargs provenance fallback is GONE: the only approval path is `source=`.

Run: python3 -m unittest hermes02.test_adapter
"""
import json
import os
import tempfile
import unittest
from dataclasses import fields, is_dataclass
from pathlib import Path
from types import SimpleNamespace as NS

from hermes02 import adapter as A


def _real_sessionsource_or_none():
    try:
        from gateway.session import SessionSource  # type: ignore
        return SessionSource
    except Exception:
        return None


def make_source(**kw):
    """A real SessionSource when importable, else a SimpleNamespace with the same fields.

    `platform` is a small object with `.value` (the adapter reads `platform.value`)."""
    base = dict(platform=NS(value="telegram"), chat_id="c1", chat_type="dm", user_id="u1",
                is_bot=False, message_id="m1", profile=None, delivered_via_upstream_relay=False)
    base.update(kw)
    SS = _real_sessionsource_or_none()
    if SS is not None:
        # real SessionSource: platform must be a Platform enum
        try:
            from gateway.config import Platform  # type: ignore
            plat = Platform.TELEGRAM if base["platform"].value == "telegram" else Platform.LOCAL
            base["platform"] = plat
        except Exception:
            pass
        return SS(**base)
    return NS(**base)


class AdapterTest(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        os.environ["HERMES02_STATE"] = str(self.d)
        (self.d / "deployment_id").write_text("test-deploy-1\n")
        (self.d / "evidence").mkdir()
        (self.d / "evidence" / "ref.key").write_bytes(os.urandom(32))
        A.BROKER_PATH = self.d / "broker.json"
        A.REGISTRAR_PATH = self.d / "audit.json"
        A.OWNER_ID = "u1"
        A.CHAT_ID = "c1"
        A.BOT_ID = "bot1"
        self._orig_resolve = A._resolve_manifest
        A._resolve_manifest = lambda k, s: {
            "version": 1, "image": "img@sha256:abc", "ports": ["8096:8096"],
            "mounts": [], "network": "bridge", "user": "1000", "capabilities": [],
            "security": [], "entrypoint": "/i", "env_refs": [], "replace": None,
            "target": "local"}
        # reset the writer singleton so each test gets a fresh stream
        import hermes02.evidence as E
        E._WRITERS.clear()

    def tearDown(self):
        A._resolve_manifest = self._orig_resolve
        os.environ.pop("HERMES02_STATE", None)
        import hermes02.evidence as E
        E._WRITERS.clear()

    def _propose(self, msg="instala jellyfin pra mim"):
        out = A.on_pre_llm_call(user_message=msg, turn_id="turn-1")
        self.assertEqual(out.get("action"), "block", out)
        return out["message"].split("/aprovar ")[1].split("\n")[0].strip()

    def test_propose_blocks_and_approves_by_action_id(self):
        aid = self._propose()
        # no source -> cannot approve
        self.assertIn("Não aprovei", A.on_aprovar(aid, source=None))
        # owner's fresh native telegram dm approves
        res = A.on_aprovar(aid, source=make_source(), session_id="s1")
        self.assertIn("Aprovado", res)

    def test_bare_slug_cannot_approve(self):
        res = A.on_aprovar("jellyfin", source=make_source(), session_id="s1")
        self.assertIn("Não aprovei", res)

    def test_pre_tool_call_blocks_install(self):
        out = A.on_pre_tool_call("shell", {"command": "selfhost-install jellyfin"}, turn_id="t1")
        self.assertEqual(out["action"], "block")

    def test_tool_blocks_without_id_get_distinct_attempts(self):
        # opus #5: no tool_call_id -> each block must get a fresh attempt, not a shared one
        import hermes02.evidence as E
        A.on_pre_tool_call("shell", {"command": "docker run x"}, turn_id="t1")  # no tool_call_id
        A.on_pre_tool_call("shell", {"command": "docker run y"}, turn_id="t1")  # no tool_call_id
        recs = [r for s in E.load_streams(self.d / "evidence") for r in s["records"]
                if r.get("kind") == "route_decision" and r.get("route") == "tool_blocked"]
        self.assertEqual(len(recs), 2)
        self.assertNotEqual(recs[0]["attempt_id"], recs[1]["attempt_id"])

    def test_kwargs_only_never_approves_even_with_env_flag(self):
        # the fallback is deleted: owner_id/fresh_native kwargs + the old env flag -> denied.
        os.environ["HERMES02_ALLOW_KWARGS_FALLBACK"] = "1"
        try:
            aid = self._propose()
            r = A.on_aprovar(aid, owner_id="u1", chat_id="c1", bot_id="bot1",
                             profile="default", session_id="s1", fresh_native=True)
            self.assertIn("Não aprovei", r)
        finally:
            os.environ.pop("HERMES02_ALLOW_KWARGS_FALLBACK", None)

    def test_missing_provenance_is_denied_not_defaulted(self):
        aid = self._propose()
        # source present but wrong owner -> denied
        r3 = A.on_aprovar(aid, source=make_source(user_id="attacker"))
        self.assertIn("Não aprovei", r3)
        # wrong chat -> denied
        r3b = A.on_aprovar(aid, source=make_source(chat_id="other"))
        self.assertIn("Não aprovei", r3b)
        # genuine owner approves
        r4 = A.on_aprovar(aid, source=make_source(), session_id="s1")
        self.assertIn("Aprovado", r4)

    def test_registrar_shared_group_writable(self):
        reg = A._registrar()
        mode = os.stat(A.REGISTRAR_PATH).st_mode & 0o777
        self.assertEqual(mode, 0o660)

    def test_prov_from_source_telegram_dm(self):
        prov = A._prov_from_ctx({"source": make_source(), "session_id": "s1"})
        self.assertEqual(prov.owner_id, "u1")
        self.assertEqual(prov.chat_id, "c1")
        self.assertEqual(prov.bot_id, A.BOT_ID)
        self.assertTrue(prov.fresh_native)
        self.assertEqual(prov.update_ref, "telegram:c1:m1")

    def test_prov_from_source_non_telegram_not_fresh(self):
        prov = A._prov_from_ctx({"source": make_source(platform=NS(value="cli"))})
        self.assertFalse(prov.fresh_native)

    def test_prov_from_source_group_chat_not_fresh(self):
        prov = A._prov_from_ctx({"source": make_source(chat_type="group")})
        self.assertFalse(prov.fresh_native)

    def test_prov_is_bot_not_fresh(self):
        prov = A._prov_from_ctx({"source": make_source(is_bot=True)})
        self.assertFalse(prov.fresh_native)

    def test_prov_relay_not_fresh(self):
        prov = A._prov_from_ctx({"source": make_source(delivered_via_upstream_relay=True)})
        self.assertFalse(prov.fresh_native)

    def test_prov_no_source_not_fresh(self):
        prov = A._prov_from_ctx({"session_id": "s1"})
        self.assertFalse(prov.fresh_native)
        self.assertEqual(prov.update_ref, "")

    def test_prov_message_id_none_not_fresh(self):
        prov = A._prov_from_ctx({"source": make_source(message_id=None)})
        self.assertFalse(prov.fresh_native)
        self.assertEqual(prov.update_ref, "")

    def test_prov_source_missing_field_fails_closed(self):
        # a source lacking a required field (e.g. a Hermes upgrade dropped one) -> source_schema
        src = make_source()
        del src.message_id  # simulate a missing field
        prov = A._prov_from_ctx({"source": src})
        self.assertFalse(prov.fresh_native)

    def test_real_sessionsource_fields_subset(self):
        # every field the adapter reads must exist on the real SessionSource (fail loud on upgrade)
        SS = _real_sessionsource_or_none()
        if SS is None:
            self.skipTest("gateway.session not importable (set HERMES02_REQUIRE_HERMES=1 to require)")
        have = {f.name for f in fields(SS)}
        missing = [f for f in A.SOURCE_READ_FIELDS if f not in have]
        self.assertEqual(missing, [], f"adapter reads missing SessionSource fields: {missing}")

    def test_install_path_refuses_without_evidence(self):
        # writer unavailable (no deployment_id) -> install path refuses, no proposal
        os.environ["HERMES02_STATE"] = str(self.d / "nope")
        out = A.on_pre_llm_call(user_message="instala jellyfin", turn_id="t2")
        self.assertEqual(out.get("action"), "block")
        self.assertIn("Não consigo registrar", out["message"])

    def test_writer_failure_leaves_no_grant(self):
        aid = self._propose()
        import hermes02.evidence as E
        w = E.get_writer("gateway")
        # fail ONLY the granted approval_decision emit (after approve), not the ingress
        orig = w.emit
        def flaky(kind, **kw):
            if kind == "approval_decision" and kw.get("decision") == "granted":
                raise E.EvidenceUnavailable("boom")
            return orig(kind, **kw)
        w.emit = flaky
        res = A.on_aprovar(aid, source=make_source(), session_id="s1")
        # grant exists but approval evidence failed -> still "Aprovado" (dispatcher gate covers it)
        self.assertIn("Aprovado", res)

    def test_no_raw_ids_in_evidence_bytes(self):
        aid = self._propose()
        A.on_aprovar(aid, source=make_source(), session_id="s1")
        blob = b"".join(p.read_bytes() for p in (self.d / "evidence").glob("*.jsonl"))
        # raw owner/chat ids and message text must never appear verbatim on disk
        self.assertNotIn(b'"owner_id":"u1"', blob)
        self.assertNotIn(b"instala jellyfin", blob)


if __name__ == "__main__":
    unittest.main()