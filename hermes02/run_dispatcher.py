#!/usr/bin/env python3
"""HERMES-02 dispatcher runner (systemd hermes02-dispatcher.service).

The SOLE executor. On start it reconciles any interrupted claims (crash recovery), then
services the queue: it polls the broker for owner-approved, unspent grants and executes each
one via the injected Docker executor. The model/adapter only PROPOSES and APPROVES (broker);
it never dispatches — so an inbound `/aprovar <id>` is carried to execution by THIS daemon,
with no manual dispatch call (codex P0 positive control).

Each grant is claimed atomically (single-use; drift/replay/provenance enforced in Broker.claim)
BEFORE any side effect, and the claim+outcome are appended to the audit log. A crash mid-flight
is reconciled on the next start from the broker's durable spent records — never silently retried.

Runs as the non-root hermes-dispatch uid against the ROOTLESS Docker socket in DOCKER_HOST.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

from hermes02.broker import Broker, Provenance
from hermes02.registrar import Registrar
from hermes02.dispatcher import Dispatcher
from hermes02.docker_executor import DockerExecutor

STATE = Path(os.environ.get("HERMES02_STATE", "/var/lib/hermes02"))
BROKER_PATH = STATE / "broker.json"
AUDIT_PATH = STATE / "audit" / "audit.json"
POLL_SECONDS = float(os.environ.get("HERMES02_POLL", "2"))


def _prov_from_grant(g: dict) -> Provenance:
    # provenance recorded at the trusted approval; fresh_native is implied (the grant only
    # exists after a fresh native owner approval). claim() re-checks identity + hash + expiry.
    return Provenance(g["owner_id"], g["chat_id"], g.get("bot_id", ""),
                      g.get("profile", "default"), g.get("session_id", ""),
                      fresh_native=True)


def drain(broker: Broker, disp: Dispatcher) -> list[str]:
    """Execute every currently-granted action once. Returns the per-action status lines.

    Each grant is isolated: a single malformed/failing grant is recorded and skipped so it
    cannot block later valid grants (codex P1 risk: one bad record stalled the whole pass).
    """
    lines = []
    for g in broker.granted_actions():
        try:
            res = disp.dispatch(g["action_id"], g["action_hash"], _prov_from_grant(g))
            lines.append(f"{g['action_id']} -> {res.status}")
        except Exception as e:  # isolate per-item; never let one grant abort the drain
            lines.append(f"{g.get('action_id', '?')} -> error: {e}")
    return lines


def main() -> int:
    broker = Broker(BROKER_PATH,
                    owner_id=os.environ.get("HERMES02_OWNER_ID", ""),
                    chat_id=os.environ.get("HERMES02_CHAT_ID", ""))
    registrar = Registrar(AUDIT_PATH)
    executor = DockerExecutor(docker_bin=os.environ.get("DOCKER_BIN", "docker"))
    disp = Dispatcher(broker, registrar, executor)
    # single-bot invariant: the owner IS the private chat. A mismatch means a misconfigured
    # group chat id -> refuse to start (opus r4: the configured owner-DM id is the real guard).
    if broker.owner_id and broker.chat_id and broker.owner_id != broker.chat_id:
        print("[dispatcher] FATAL: HERMES02_OWNER_ID != HERMES02_CHAT_ID "
              "(single-bot requires the owner's private DM chat id)", flush=True)
        return 2
    # crash recovery first: classify any claimed-but-unresolved action, never re-execute a spend
    for r in disp.reconcile():
        print(f"[reconcile] {r.action_id} -> {r.status}", flush=True)
    print("[dispatcher] ready; DOCKER_HOST=", os.environ.get("DOCKER_HOST", "(default)"),
          "poll=", POLL_SECONDS, flush=True)
    # service loop: drain owner-approved grants as they appear (the adapter never dispatches)
    while True:
        try:
            for line in drain(broker, disp):
                print(f"[dispatch] {line}", flush=True)
        except Exception as e:  # keep the daemon alive; a bad grant must not kill the unit
            print(f"[dispatcher] drain error: {e}", flush=True)
        time.sleep(POLL_SECONDS)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())