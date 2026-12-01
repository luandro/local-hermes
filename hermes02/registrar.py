#!/usr/bin/env python3
"""HERMES-02 — registrar: append-only, tamper-evident audit log (codex plan step 4).

A SEPARATE collector (own uid in production) owns the log. Producers (broker/dispatcher)
submit events over a permissioned socket; they have NO file write/delete/truncate access to
the log itself. Each event is keyed by the action_id + action_hash and hash-chained so any
tampering with the tail is detectable against the last anchored checkpoint.

Events recorded (one action_id, one hash):
  proposal   — a pending action was created (with the trusted display shown to the owner)
  approval   — owner approved (or rejected) the exact hash
  claim      — dispatcher atomically claimed it (before any side effect)
  outcome    — execution result (success/failure/indeterminate) + reconciliation
  reject     — a request rejected before an action existed (request_id, reason)

Durable event ids + idempotent append: re-submitting the same event id is a no-op, so a
producer crash/retry cannot double-log. The chain head is checkpointed; an external anchor
(not implemented here) can pin it for audit-owner-tamper evidence.

Pure stdlib. The socket wiring (step 6) connects real producers; tests use append() directly.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

_GENESIS = "0" * 64
_VALID_EVENTS = ("proposal", "approval", "reject", "claim", "outcome", "reconcile")


@dataclass(frozen=True)
class AuditEvent:
    event_id: str
    action_id: str
    action_hash: str
    kind: str                 # one of _VALID_EVENTS
    detail: dict              # event-specific (display, reason, outcome, runtime_label, ...)


class Registrar:
    """Append-only, hash-chained audit log. One writer (the collector) in production."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        # initialize UNDER the lock so two service uids racing on first init can't both
        # create the file (codex P1 blocker: first-init was outside the lock).
        with self._locked():
            if not self.path.exists():
                self._write({"version": 1, "head": _GENESIS, "events": [], "seen": {}})
        for f in (self.path, self.lock_path):
            try:
                os.chmod(f, 0o660)
            except OSError:
                pass

    @contextlib.contextmanager
    def _locked(self):
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o660)
        try:
            # best-effort: force group-writable regardless of umask (may be EPERM under a
            # hardened unit; install.sh pre-creates the lock 0660). Never fatal.
            try:
                os.fchmod(fd, 0o660)
            except OSError:
                pass
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _read(self) -> dict:
        return json.loads(self.path.read_text())

    def _write(self, data: dict) -> None:
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), suffix=".tmp")
        os.fchmod(fd, 0o660)
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f, ensure_ascii=False, sort_keys=True)
                f.flush(); os.fsync(f.fileno())
            os.replace(tmp, self.path)
            dfd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except Exception:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    def _find(self, data: dict, event_id: str):
        for e in data["events"]:
            if e["body"]["event_id"] == event_id:
                return e
        return None

    def append(self, ev: AuditEvent) -> bool:
        """Append one event. Returns False if an IDENTICAL event_id was already logged.
        A conflicting event_id (same id, different payload) raises -> never a silent dup."""
        if ev.kind not in _VALID_EVENTS:
            raise ValueError(f"bad event kind {ev.kind!r}")
        with self._locked():
            data = self._read()
            if ev.event_id in data["seen"]:
                existing = self._find(data, ev.event_id)
                if existing and existing["body"]["action_hash"] == ev.action_hash \
                   and existing["body"]["kind"] == ev.kind \
                   and existing["body"]["detail"] == ev.detail:
                    return False
                raise ValueError(f"conflicting event_id {ev.event_id!r}")
            prev = data["head"]
            body = {"event_id": ev.event_id, "action_id": ev.action_id,
                    "action_hash": ev.action_hash, "kind": ev.kind,
                    "detail": ev.detail, "prev": prev, "ts": time.time()}
            chain = hashlib.sha256(json.dumps(body, sort_keys=True,
                                              separators=(",", ":"), ensure_ascii=False
                                              ).encode()).hexdigest()
            data["events"].append({"seq": len(data["events"]), "body": body, "chain": chain})
            data["seen"][ev.event_id] = chain
            data["head"] = chain
            self._write(data)
        return True

    def verify_chain(self) -> bool:
        """Recompute the chain; False if any event was altered or the tail was truncated
        relative to the stored head."""
        data = self._read()
        prev = _GENESIS
        for e in data["events"]:
            body = {**e["body"], "prev": prev}
            chain = hashlib.sha256(json.dumps(body, sort_keys=True,
                                              separators=(",", ":"), ensure_ascii=False
                                              ).encode()).hexdigest()
            if chain != e["chain"]:
                return False
            prev = chain
        return prev == data["head"]

    def head(self) -> str:
        return self._read()["head"]

    def events_for(self, action_id: str) -> list[dict]:
        return [e for e in self._read()["events"] if e["body"]["action_id"] == action_id]

    def events_for_kind(self, action_id: str, kind: str) -> list[dict]:
        return [e for e in self._read()["events"]
                if e["body"]["action_id"] == action_id and e["body"]["kind"] == kind]

    def events_for_all_kind(self, kind: str) -> list[dict]:
        return [e for e in self._read()["events"] if e["body"]["kind"] == kind]


# --- self-test -----------------------------------------------------------------
if __name__ == "__main__":
    tmp = Path(tempfile.mkdtemp()) / "audit.json"
    r = Registrar(tmp)
    h = "a" * 64
    assert r.append(AuditEvent("e1", "act1", h, "proposal", {"display": "plano ..."}))
    assert r.append(AuditEvent("e2", "act1", h, "approval", {"owner": "o1"}))
    assert r.append(AuditEvent("e3", "act1", h, "claim", {"rt": "rt_act1"}))
    assert not r.append(AuditEvent("e2", "act1", h, "approval", {"owner": "o1"}))  # dup
    assert r.verify_chain()
    # tamper: rewrite an event detail without updating the chain
    data = json.loads(tmp.read_text())
    data["events"][1]["body"]["detail"]["owner"] = "attacker"
    tmp.write_text(json.dumps(data))
    assert not r.verify_chain()
    print("registrar.py self-test OK; head:", r.head()[:16], "…")