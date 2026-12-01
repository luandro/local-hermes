#!/usr/bin/env python3
"""Clean-room smoke test: runs the 36 unit tests, then the adapter propose/approve e2e
(live-catalog-independent, uses a fake resolver). Proves the core works on a fresh box."""
import subprocess, sys, tempfile
from pathlib import Path

# 1. unit suite
rc = subprocess.run([sys.executable, "-m", "unittest", "discover",
                     "-s", "hermes02", "-p", "test_*.py"]).returncode
if rc != 0:
    sys.exit(rc)

# 2. adapter propose -> owner approve (no model, no root)
from hermes02 import adapter as A
import os
d = Path(tempfile.mkdtemp())
A.BROKER_PATH = d / "broker.json"; A.REGISTRAR_PATH = d / "audit.json"
A.OWNER_ID = "424242"; A.CHAT_ID = "424242"; A.BOT_ID = "999"
# evidence state (install path is fail-closed without it)
os.environ["HERMES02_STATE"] = str(d)
(d / "deployment_id").write_text("smoke-deploy-1\n")
(d / "evidence").mkdir()
(d / "evidence" / "ref.key").write_bytes(os.urandom(32))
A._resolve_manifest = lambda k, s: {
    "version": 1, "image": "img@sha256:abc", "ports": ["127.0.0.1:8099:80"],
    "mounts": [], "network": "bridge", "user": "1000", "capabilities": [],
    "security": [], "entrypoint": "", "env_refs": [], "replace": None, "target": "local"}

from types import SimpleNamespace as NS
src = NS(platform=NS(value="telegram"), chat_id="424242", chat_type="dm", user_id="424242",
         is_bot=False, message_id="m-smoke", profile=None, delivered_via_upstream_relay=False)
out = A.on_pre_llm_call(user_message="instala nginx pelo catálogo", turn_id="t-smoke")
assert out.get("action") == "block", out
aid = out["message"].split("/aprovar ")[1].split("\n")[0].strip()
assert "Não aprovei" in A.on_aprovar(aid, source=None)            # model can't self-approve
ok = A.on_aprovar(aid, source=src, session_id="s1")  # owner approves
assert "Aprovado" in ok, ok
print("\n[adapter e2e] propose/block, model-self-approve BLOCKED, owner-approve OK")
print("[clean-room] ALL GOOD on", sys.platform)