#!/usr/bin/env python3
"""aprovar_real.py — drive /aprovar through the REAL Hermes SessionSource (P2 step 4).

Runs INSIDE the VM guest under the hermes-sessvenv (py3.11 + pinned wheels + hermes-agent
source). Replaces the SimpleNamespace stub so `fresh_native` is asserted on Hermes' real
dataclass, via the real invoke_plugin_command boundary.

Usage:
  aprovar_real.py <action_id> --user U --chat C --message-id M --session-id S
                  [--relay] [--expect-fresh 0|1] [--state DIR] [--broker PATH] [--audit PATH]

Prints JSON {"reply", "attempt_id", "fresh_native", "module"} and exits 3 on assertion failure.
"""
from __future__ import annotations

import argparse
import json
import sys


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("action_id")
    ap.add_argument("--user", required=True)
    ap.add_argument("--chat", required=True)
    ap.add_argument("--message-id", required=True)
    ap.add_argument("--session-id", required=True)
    ap.add_argument("--relay", action="store_true")
    ap.add_argument("--expect-fresh", type=int, default=1)
    ap.add_argument("--state", default="/var/lib/hermes02")
    ap.add_argument("--broker", default="/var/lib/hermes02/broker.json")
    ap.add_argument("--audit", default="/var/lib/hermes02/audit/audit.json")
    a = ap.parse_args()

    # the REAL types, from the installed hermes-agent source on PYTHONPATH
    from gateway.session import SessionSource, build_session_key
    from gateway.config import Platform
    from hermes_cli.plugin_command_dispatch import invoke_plugin_command

    if type(SessionSource).__module__ != "gateway.session" and \
       SessionSource.__module__ != "gateway.session":
        print(json.dumps({"error": "SessionSource not from gateway.session",
                          "module": SessionSource.__module__}))
        return 3

    import os
    os.environ["HERMES02_STATE"] = a.state
    os.environ["HERMES02_BROKER"] = a.broker
    os.environ["HERMES02_AUDIT"] = a.audit
    os.environ.setdefault("HERMES02_OWNER_ID", a.user)
    os.environ.setdefault("HERMES02_CHAT_ID", a.chat)
    os.environ.setdefault("HERMES02_BOT_ID", "999")

    from hermes02 import adapter as A

    cmds: dict = {}

    class FakeCtx:
        def register_hook(self, *a, **k):
            pass

        def register_command(self, name, handler=None, **k):
            cmds[name] = handler

    A.register(FakeCtx())  # handler obtained via the REAL register() path
    handler = cmds.get("aprovar")
    if handler is None:
        print(json.dumps({"error": "aprovar handler not registered"}))
        return 3

    src = SessionSource(platform=Platform.TELEGRAM, chat_id=a.chat, chat_type="dm",
                        user_id=a.user, message_id=a.message_id, is_bot=False,
                        delivered_via_upstream_relay=a.relay)
    out = invoke_plugin_command(handler, a.action_id, source=src, session_id=a.session_id,
                               session_key=build_session_key(src),
                               platform=src.platform.value)

    # read the evidence stream and assert the ingress fresh_native for this command attempt
    from hermes02.evidence import load_streams, get_writer
    w = get_writer("gateway")
    attempt = w.attempt_for_command(f"telegram:{a.chat}:{a.message_id}")
    fresh = None
    for s in load_streams(w.dir):
        for r in s["records"]:
            if r.get("kind") == "ingress" and r.get("attempt_id") == attempt:
                fresh = r.get("fresh_native")
    result = {"reply": out, "attempt_id": attempt, "fresh_native": fresh,
              "module": SessionSource.__module__}
    print(json.dumps(result))
    expected = bool(a.expect_fresh)
    if fresh is not expected:
        print(json.dumps({"error": f"fresh_native={fresh} expected {expected}"}))
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())