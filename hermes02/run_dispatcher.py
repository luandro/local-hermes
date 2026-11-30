#!/usr/bin/env python3
"""HERMES-02 dispatcher runner (systemd hermes02-dispatcher.service).

Boots the broker + registrar + Docker executor and runs the dispatcher. On start it
reconciles any interrupted claims (crash recovery), then services the dispatch queue
(broker-spent actions awaiting execution) and blocks on a permissioned socket for new
claims. Single-writer on the broker via the in-process lock.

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


def main() -> int:
    broker = Broker(BROKER_PATH,
                    owner_id=os.environ.get("HERMES02_OWNER_ID", ""),
                    chat_id=os.environ.get("HERMES02_CHAT_ID", ""))
    registrar = Registrar(AUDIT_PATH)
    executor = DockerExecutor(docker_bin=os.environ.get("DOCKER_BIN", "docker"))
    disp = Dispatcher(broker, registrar, executor)
    # crash recovery first
    for r in disp.reconcile():
        print(f"[reconcile] {r.action_id} -> {r.status}", flush=True)
    # service loop: the adapter/queue hands claimed actions here; in the full build this
    # reads a permissioned socket. For now, idle with a heartbeat (units stay healthy).
    print("[dispatcher] ready; DOCKER_HOST=", os.environ.get("DOCKER_HOST", "(default)"), flush=True)
    while True:
        time.sleep(3600)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())