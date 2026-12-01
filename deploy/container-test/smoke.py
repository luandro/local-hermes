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
d = Path(tempfile.mkdtemp())
A.BROKER_PATH = d / "broker.json"; A.REGISTRAR_PATH = d / "audit.json"
A.OWNER_ID = "244055394"; A.CHAT_ID = "244055394"; A.BOT_ID = "8673101426"
A._resolve_manifest = lambda k, s: {
    "version": 1, "image": "img@sha256:abc", "ports": ["127.0.0.1:8099:80"],
    "mounts": [], "network": "bridge", "user": "1000", "capabilities": [],
    "security": [], "entrypoint": "", "env_refs": [], "replace": None, "target": "local"}

out = A.on_pre_llm_call(user_message="instala nginx pelo catálogo")
assert out.get("action") == "block", out
aid = out["message"].split("/aprovar ")[1].split("\n")[0].strip()
assert "Não aprovei" in A.on_aprovar(aid, user_message="x")            # model can't self-approve
ok = A.on_aprovar(aid, owner_id="244055394", chat_id="244055394", bot_id="8673101426",
                  profile="default", session_id="s1", fresh_native=True)  # owner approves
assert "Aprovado" in ok, ok
print("\n[adapter e2e] propose/block, model-self-approve BLOCKED, owner-approve OK")
print("[clean-room] ALL GOOD on", sys.platform)