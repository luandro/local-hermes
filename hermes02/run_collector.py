#!/usr/bin/env python3
"""HERMES-02 collector runner (systemd hermes02-collector.service).

Sole owner of the append-only audit log. Producers (broker/dispatcher) submit events over a
permissioned socket; the collector appends them (locked, hash-chained) and checkpoints the head.
Runs as the non-root hermes-collector uid.

This is the durable-audit sink; in the full build it listens on /var/lib/hermes02/audit.sock.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

from hermes02.registrar import Registrar

STATE = Path(os.environ.get("HERMES02_STATE", "/var/lib/hermes02"))
AUDIT_PATH = STATE / "audit" / "audit.json"


def main() -> int:
    reg = Registrar(AUDIT_PATH)
    ok = reg.verify_chain()
    print(f"[collector] ready; chain_ok={ok}; head={reg.head()[:16]}…", flush=True)
    # In the full build this accepts append requests on a permissioned socket. For now it
    # stays alive and periodically re-verifies the chain (tamper-evidence heartbeat).
    while True:
        time.sleep(3600)
        if not reg.verify_chain():
            print("[collector] WARNING: audit chain broken", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())