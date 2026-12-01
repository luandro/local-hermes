#!/usr/bin/env python3
"""HERMES-02 — trusted broker: immutable pending actions + hash-bound single-use approval.

Implements codex plan step 2 and senior blocker B3. The broker is the ONLY component that
may (a) create a pending action from a typed request, (b) bind an owner approval to that
exact action hash, and (c) atomically claim it once for execution. The model can SUBMIT a
proposal but can NEVER mint or claim an approval.

Two-step approval (defeats "owner tricked into /aprovar <slug>"):
  1. propose(kind, slug, resolve_manifest, provenance) -> PendingAction(action_id, hash, display)
     The owner is shown the EXACT frozen effects (recipe, image digest, ports, mounts, replace).
  2. approve(action_id, provenance) -> Grant   [requires a FRESH native owner message that
     references the action_id AND matches owner_id/chat_id/bot_id; bound to the full hash]
  3. claim(action_id, action_hash) -> FrozenAction   [single-use, atomic; drift -> rejected]

Provenance is captured at the trusted ingress (Telegram adapter), NOT reconstructed from
session metadata. A grant is bound to: action_id + full hash + owner_id + chat_id + bot_id +
profile + session + expiry. The generic local command path cannot satisfy provenance.

Durability: a file-backed store (atomic replace) survives restarts; spent claims persist so a
replayed/duplicate delivery cannot execute twice. Crash after claim -> outcome is reconciled
by the dispatcher (later step); the claim is never silently retried.

This module has no Telegram/Docker dependency — it is the pure trust logic, unit-tested in
isolation. The adapter wiring (step 6) supplies real provenance.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from hermes02.actions import (ActionRequest, AdmissionError, FrozenAction, freeze,
                              parse_request, verify_frozen)

_APPROVAL_TTL_S = 600.0
_STORE_VERSION = 1


def _deployment_id_file() -> str:
    """Single source of truth for the deployment id (file written by install.sh).

    Reads HERMES02_STATE/deployment_id. Missing/empty -> "" (the grant is then non-executable
    until evidence is repaired; the broker stays authoritative for identity/hash)."""
    try:
        p = Path(os.environ.get("HERMES02_STATE", "/var/lib/hermes02")) / "deployment_id"
        return p.read_text().strip()
    except OSError:
        return ""


@dataclass(frozen=True)
class Provenance:
    """Captured at trusted ingress. The model cannot fabricate these."""
    owner_id: str
    chat_id: str
    bot_id: str
    profile: str
    session_id: str
    fresh_native: bool          # a real inbound message/callback, not reconstructed
    update_ref: str = ""        # trusted ingress update id (evidence linkage; not auth)


@dataclass(frozen=True)
class PendingAction:
    action_id: str
    request: ActionRequest
    frozen: FrozenAction
    created_at: float
    display: str                # operator-rendered exact effects (PT), shown to owner


class BrokerError(RuntimeError):
    # reason is a stable machine code for evidence classification (P2); message is human text.
    def __init__(self, message: str, reason: str = "broker_error"):
        super().__init__(message)
        self.reason = reason


class Broker:
    """File-backed, single-writer trust broker. Use one instance per host."""

    def __init__(self, path: Path, owner_id: str = "", chat_id: str = ""):
        self.path = Path(path)
        path = self.path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # sidecar lock file: os.replace changes the data file's inode, so the lock
        # must live on a STABLE separate file (codex core-review blocker #1).
        self.lock_path = path.with_suffix(path.suffix + ".lock")
        # the ONLY owner/chat the broker will authorize (set by trusted config, NOT
        # by the caller). Empty => no owner configured => approve() always refuses.
        self.owner_id = owner_id
        self.chat_id = chat_id
        # initialize UNDER the lock so a delayed initializer can't overwrite state
        # another instance already committed (codex re-review B1 residual).
        with self._locked():
            if not self.path.exists():
                self._write({"version": _STORE_VERSION, "pending": {},
                             "grants": {}, "spent": {}, "holds": {}})
        for f in (self.path, self.lock_path):
            try:
                # BOTH the data file and the lock are group-writable (group hermes02): the
                # TRUSTED adapter (gateway user, in group hermes02) proposes/approves and the
                # dispatcher claims — both must open the same lock. The UNTRUSTED model worker
                # is NOT in hermes02 and cannot traverse /var/lib/hermes02 (2750).
                os.chmod(f, 0o660)
            except OSError:
                pass

    @contextlib.contextmanager
    def _locked(self):
        # exclusive lock spanning the whole read-modify-write transaction; fsync the
        # data file before replace and the parent dir after, before releasing.
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o660)
        try:
            # best-effort: force group-writable regardless of umask. May be EPERM under a
            # hardened unit (no CAP_FOWNER); install.sh pre-creates the lock 0660, so this
            # is belt-and-suspenders, never fatal.
            try:
                os.fchmod(fd, 0o660)
            except OSError:
                pass
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    # --- persistence (atomic) -------------------------------------------------
    def _read(self) -> dict:
        return json.loads(self.path.read_text())

    def _write(self, data: dict) -> None:
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), suffix=".tmp")
        try:
            os.fchmod(fd, 0o660)   # group-writable (hermes02) so the trusted adapter + dispatcher share it
            with os.fdopen(fd, "w") as f:
                json.dump(data, f, ensure_ascii=False, sort_keys=True)
                f.flush(); os.fsync(f.fileno())
            os.replace(tmp, self.path)
            # fsync the parent dir so the rename is durable across crash
            dfd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(dfd)   # must be durable before we report success
            finally:
                os.close(dfd)
        except Exception:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    # --- step 1: propose (model may trigger; broker freezes) ------------------
    def propose(self, raw_request: dict, resolve_manifest: Callable[[str, str], dict],
                render: Callable[[PendingAction], str], attempt_id: str = "") -> PendingAction:
        req = parse_request(raw_request)            # B1: positive admission, or raise
        frozen = freeze(req, resolve_manifest)      # B3: trusted resolve + content hash
        action_id = "act_" + uuid.uuid4().hex[:16]
        created = time.time()
        # render from a deep-copy snapshot so the renderer cannot mutate the manifest
        # that gets persisted/hashed (codex re-review B3 residual).
        frozen_snapshot = FrozenAction(kind=frozen.kind, slug=frozen.slug,
                                       manifest=__import__("copy").deepcopy(frozen.manifest),
                                       action_hash=frozen.action_hash,
                                       executor_version=frozen.executor_version)
        display = render(PendingAction(action_id=action_id, request=req,
                                       frozen=frozen_snapshot, created_at=created, display=""))
        pa = PendingAction(action_id=action_id, request=req, frozen=frozen,
                           created_at=created, display=display)
        with self._locked():
            data = self._read()
            data["pending"][action_id] = {
                "request": {"kind": req.kind, "params": req.params},
                "frozen": {"kind": frozen.kind, "slug": frozen.slug,
                           "manifest": frozen.manifest, "action_hash": frozen.action_hash,
                           "executor_version": frozen.executor_version},
                "created_at": pa.created_at, "display": pa.display,
                "attempt_id": attempt_id,
            }
            self._write(data)
        return pa

    def get_pending(self, action_id: str) -> Optional[PendingAction]:
        data = self._read()
        p = data["pending"].get(action_id)
        if not p:
            return None
        fz = p["frozen"]
        frozen = FrozenAction(kind=fz["kind"], slug=fz["slug"], manifest=fz["manifest"],
                              action_hash=fz["action_hash"], executor_version=fz["executor_version"])
        req = ActionRequest(kind=p["request"]["kind"], params=p["request"]["params"])
        return PendingAction(action_id=action_id, request=req, frozen=frozen,
                             created_at=p["created_at"], display=p["display"])

    # --- step 2: approve (fresh native owner message bound to the action) -----
    def approve(self, action_id: str, prov: Provenance, attempt_id: str = "") -> dict:
        if not prov.fresh_native:
            raise BrokerError("approval requires a fresh native owner message", reason="not_fresh_native")
        # the signer identity must be complete: a missing bot id cannot mint a grant
        # (codex P1: owner/chat alone were accepted with an empty bot).
        if not prov.owner_id or not prov.chat_id or not prov.bot_id:
            raise BrokerError("approval requires full owner/chat/bot identity", reason="incomplete_signer")
        # a grant with no update_ref could never be executed (granted_actions requires it) and
        # has no evidence to join against -> refuse (opus Q3 defensive).
        if not prov.update_ref:
            raise BrokerError("approval requires an update reference (fresh message id)",
                              reason="no_update_ref")
        # blocker #2: authorize ONLY the configured owner in the configured private
        # chat. A caller-asserted identity that doesn't match config is refused, so a
        # model tool / local command path cannot mint a grant by faking Provenance.
        if not self.owner_id or not self.chat_id:
            raise BrokerError("broker has no configured owner/chat; approval disabled", reason="no_owner_config")
        if prov.owner_id != self.owner_id or prov.chat_id != self.chat_id:
            raise BrokerError("approval is not from the configured owner private chat", reason="wrong_signer")
        with self._locked():
            data = self._read()
            p = data["pending"].get(action_id)
            if not p:
                raise BrokerError("no pending action for that id (approve the shown plan first)", reason="no_pending")
            if action_id in data["spent"]:
                raise BrokerError("action already spent (single-use)", reason="already_spent")
            if action_id in data["grants"]:
                # refuse to re-approve an unspent grant: a re-delivered message must not
                # overwrite the grant or extend its expiry (opus P2).
                raise BrokerError("action already approved (pending execution)", reason="already_approved")
            now = time.time()
            if now - p["created_at"] > _APPROVAL_TTL_S:
                raise BrokerError("pending plan expired; propose again", reason="expired")
            grant = {
                "action_hash": p["frozen"]["action_hash"],
                "owner_id": prov.owner_id, "chat_id": prov.chat_id, "bot_id": prov.bot_id,
                "profile": prov.profile, "session_id": prov.session_id,
                "expiry": now + _APPROVAL_TTL_S,
                # durable approval evidence in the SAME write as the grant (codex P1:
                # closes the dual-write gap — the grant is the authoritative approval record;
                # the audit "approval" event is a projection reconciled from it).
                "approved_at": now, "update_ref": prov.update_ref,
                # single source of truth for deployment id (file, not env); the approval
                # attempt is minted by the gateway command (opus step-3 plan).
                "deployment_id": _deployment_id_file(),
                "attempt_id": attempt_id,
            }
            data["grants"][action_id] = grant
            self._write(data)
        return grant

    def granted_actions(self) -> list[dict]:
        """Owner-approved, unspent, unexpired grants for the dispatcher to execute.

        The dispatcher is the SOLE executor: it polls this and claims+executes each item,
        reconstructing the Provenance recorded at the trusted approval. The model can never
        appear here (it cannot mint a grant). Fail-closed: a grant whose owner/chat no longer
        matches the configured identity, or whose pending record is gone, is skipped. The
        per-item hash is re-verified by claim() (drift -> rejected) before any side effect.
        """
        data = self._read()
        now = time.time()
        out: list[dict] = []
        if not self.owner_id or not self.chat_id:
            return out
        for action_id, g in data["grants"].items():
            try:
                if action_id in data["spent"]:
                    continue
                if now >= g.get("expiry", 0):   # reject AT the expiry boundary (>= not >)
                    continue
                if g.get("owner_id") != self.owner_id or g.get("chat_id") != self.chat_id:
                    continue
                if action_id not in data["pending"]:
                    continue
                # require the atomic approval evidence written WITH the grant (codex: treat
                # the grant as authoritative; a record lacking it is not executable until
                # audit-repair). Grants created before this field existed are not executed.
                if not g.get("update_ref"):
                    continue
                # require the approval attempt (opus step-3): no execution without an
                # evidence attempt to join against.
                if not g.get("attempt_id"):
                    continue
                out.append({
                    "action_id": action_id,
                    "action_hash": g["action_hash"],
                    "owner_id": g["owner_id"], "chat_id": g["chat_id"],
                    "bot_id": g["bot_id"], "profile": g["profile"],
                    "session_id": g["session_id"],
                    "attempt_id": g["attempt_id"],
                    "deployment_id": g.get("deployment_id", ""),
                })
            except Exception:
                # isolate a malformed record so it can't stall every later valid grant
                # (codex P1: enumeration projected the full list before per-item handling).
                continue
        return out

    def spent_actions(self) -> list[dict]:
        """Return all spent action_ids with their runtime_label + hash (for reconcile).
        A claim is persisted here BEFORE the dispatcher runs, so a crash between spend
        and the registrar claim append is still discoverable (codex blocker #4)."""
        return [{"action_id": k, "runtime_label": v.get("runtime_label"),
                 "claimed_at": v.get("claimed_at"),
                 "action_hash": v.get("action_hash"),
                 "attempt_id": v.get("attempt_id"),
                 "deployment_id": v.get("deployment_id"),
                 "target": v.get("target"), "image": v.get("image")}
                for k, v in self._read()["spent"].items()]

    def set_hold(self, target: str, reason: str) -> None:
        """Block further mutations on a target after an indeterminate outcome."""
        if not target:
            return
        with self._locked():
            data = self._read()
            data.setdefault("holds", {})[target] = {"reason": reason, "ts": time.time()}
            self._write(data)

    def is_held(self, target: str) -> bool:
        return bool(target) and target in self._read().get("holds", {})

    # --- step 3: claim (single-use, atomic, drift-checked) --------------------
    def claim(self, action_id: str, claimed_hash: str, prov: Provenance) -> FrozenAction:
        with self._locked():
            data = self._read()
            g = data["grants"].get(action_id)
            if not g:
                raise BrokerError("no grant for that action (owner must approve first)", reason="no_grant")
            if action_id in data["spent"]:
                raise BrokerError("already claimed/spent (replay blocked)", reason="already_spent")
            if time.time() >= g["expiry"]:    # reject AT the expiry boundary (>= not >)
                raise BrokerError("grant expired", reason="expired")
            if (g["owner_id"], g["chat_id"], g["bot_id"], g["profile"], g["session_id"]) != \
               (prov.owner_id, prov.chat_id, prov.bot_id, prov.profile, prov.session_id):
                raise BrokerError("provenance mismatch (wrong owner/chat/session)", reason="provenance_mismatch")
            # re-check against CURRENT config: a grant must not survive an owner/chat
            # reconfiguration (codex re-review B2 residual).
            if not self.owner_id or not self.chat_id or \
               prov.owner_id != self.owner_id or prov.chat_id != self.chat_id:
                raise BrokerError("approval not from the currently configured owner/chat", reason="wrong_signer")
            p = data["pending"].get(action_id)
            if not p:
                raise BrokerError("pending record missing", reason="no_pending")
            if claimed_hash != g["action_hash"] or claimed_hash != p["frozen"]["action_hash"]:
                raise BrokerError("action hash drift; re-propose required", reason="hash_drift")
            fz = p["frozen"]
            frozen = FrozenAction(kind=fz["kind"], slug=fz["slug"], manifest=fz["manifest"],
                                  action_hash=fz["action_hash"], executor_version=fz["executor_version"])
            if not verify_frozen(frozen):
                raise BrokerError("frozen manifest fails self-hash", reason="hash_selfcheck")
            # atomic single-use spend BEFORE returning (under the lock, so no concurrent
            # claim can read the same unspent grant).
            data["spent"][action_id] = {"claimed_at": time.time(),
                                        "runtime_label": "rt_" + action_id,
                                        "action_hash": frozen.action_hash,
                                        "attempt_id": g.get("attempt_id"),
                                        "deployment_id": g.get("deployment_id"),
                                        "target": frozen.manifest.get("target"),
                                        "image": frozen.manifest.get("image")}
            self._write(data)
        return frozen


# --- self-test -----------------------------------------------------------------
if __name__ == "__main__":
    import hashlib
    tmp = Path(tempfile.mkdtemp()) / "broker.json"
    b = Broker(tmp, owner_id="owner1", chat_id="chat1")
    resolve = lambda k, s: {"version": 1, "image": "img@sha256:abc",
                            "ports": ["8096:8096"], "mounts": ["/srv:/config"],
                            "network": "bridge", "user": "1000", "capabilities": [],
                            "security": [], "entrypoint": "/init", "env_refs": [],
                            "replace": None}
    render = lambda pa: f"Instalar {pa.frozen.slug}: {pa.frozen.manifest}"
    owner = Provenance("owner1", "chat1", "bot1", "default", "sess1", fresh_native=True)

    pa = b.propose({"kind": "selfhost-install", "params": {"slug": "jellyfin"}}, resolve, render)
    # approve without fresh native -> rejected
    try:
        b.approve(pa.action_id, Provenance("owner1", "chat1", "bot1", "default", "sess1", fresh_native=False))
        raise SystemExit("FAIL: approved without fresh native")
    except BrokerError:
        pass
    b.approve(pa.action_id, owner)
    # claim with wrong hash -> rejected (drift)
    try:
        b.claim(pa.action_id, "deadbeef", owner); raise SystemExit("FAIL: drift not caught")
    except BrokerError:
        pass
    # correct claim -> ok, single-use
    fz = b.claim(pa.action_id, pa.frozen.action_hash, owner)
    assert fz.slug == "jellyfin"
    try:
        b.claim(pa.action_id, pa.frozen.action_hash, owner); raise SystemExit("FAIL: replay not blocked")
    except BrokerError:
        pass
    # provenance mismatch (different session) on a fresh action -> rejected
    pa2 = b.propose({"kind": "selfhost-install", "params": {"slug": "immich"}}, resolve, render)
    b.approve(pa2.action_id, owner)
    try:
        b.claim(pa2.action_id, pa2.frozen.action_hash,
                Provenance("owner1", "chat1", "bot1", "default", "OTHER", fresh_native=True))
        raise SystemExit("FAIL: provenance mismatch not caught")
    except BrokerError:
        pass
    print("broker.py self-test OK")