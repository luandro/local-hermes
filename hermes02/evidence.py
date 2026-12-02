#!/usr/bin/env python3
"""HERMES-02 — private evidence stream (P2 step 3).

A per-process, append-only JSONL stream of `hermes02_evidence.v1` events under
/var/lib/hermes02/evidence/. It records the *ingress → decision → execution* lifecycle with an
`attempt_id`, a `deployment_id` and OPAQUE references (HMAC) — never raw ids, message text or
commands. The broker grant is the authoritative approval record; this stream is the durable,
tamper-evident evidence the statistical gate (step 5) and the joiner (step 4) consume.

Design (opus step-3 plan, 2026-12-01):
  * ONE file per writer PROCESS: evidence/<producer>.<stream_epoch>.jsonl, stream_epoch=uuid4.
    seq starts at 0 with a `stream_open` event; an empty/headless file is therefore a gap.
  * `event_id` is SEMANTIC (sha256 of deployment_id|kind|event_key), never the seq, so a repair
    re-emits the SAME event_id (idempotent). `event_key` per kind is in `_event_key`.
  * `ref(kind, raw) = r_ + HMAC-SHA256(key, kind:raw)[:24]`; `ref_key_id` in the envelope so refs
    from different keys never join.
  * deployment_id + ref.key are read from disk (install.sh creates them once); missing -> the
    writer is UNAVAILABLE and proposal/approval paths fail closed (no grant without evidence).

Pure stdlib. No Telegram / Docker / model.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional

SCHEMA = "hermes02_evidence.v1"
POLICY_VERSION = "hermes02-3"
_VALID_KINDS = ("stream_open", "ingress", "route_decision", "proposal", "approval_decision",
                "claim", "outcome", "reconcile", "runtime_obs")


class EvidenceUnavailable(RuntimeError):
    """The evidence stream cannot be written (missing deployment_id/key/dir). Fail closed."""


def state_dir() -> Path:
    return Path(os.environ.get("HERMES02_STATE", "/var/lib/hermes02"))


def deployment_id() -> str:
    """Read the file-based deployment id; raise if missing/empty (single source of truth)."""
    p = state_dir() / "deployment_id"
    try:
        did = p.read_text().strip()
    except OSError as e:
        raise EvidenceUnavailable(f"deployment_id unreadable: {e}") from e
    if not did:
        raise EvidenceUnavailable("deployment_id missing/empty")
    return did


def _ref_key_path() -> Path:
    return state_dir() / "evidence" / "ref.key"


def _load_key() -> bytes:
    p = _ref_key_path()
    try:
        key = p.read_bytes()
    except OSError as e:
        raise EvidenceUnavailable(f"ref.key unreadable: {e}") from e
    if len(key) != 32:
        raise EvidenceUnavailable("ref.key must be 32 bytes")
    return key


def _event_key(kind: str, *, action_id: Optional[str], attempt_id: Optional[str],
               status: Optional[str], decision: Optional[str], reason: Optional[str],
               window_id: Optional[str] = None, container_id: Optional[str] = None) -> str:
    """Deterministic, semantic key per event so a repair re-emits the SAME event_id."""
    if kind == "proposal":
        return action_id or ""
    if kind == "approval_decision":
        return f"{action_id}|{attempt_id}|{decision}|{reason or ''}"
    if kind == "claim":
        return action_id or ""
    if kind == "outcome":
        return f"{action_id}|{status}"
    if kind == "reconcile":
        return f"{action_id}|{decision}"
    if kind in ("ingress", "route_decision"):
        return attempt_id or ""
    if kind == "runtime_obs":
        # keyed by window+container so a second window for the same container (post-reboot)
        # is a DISTINCT event, not a conflicting-event-id (opus step-4 Q4.2).
        return f"{window_id or ''}|{container_id or ''}"
    return f"{kind}|{action_id or ''}|{attempt_id or ''}"


class EvidenceWriter:
    """One writer per process (use get_writer). Thread-safe; one os.write+fsync per event."""

    def __init__(self, producer: str):
        self.producer = producer
        self.deployment_id = deployment_id()          # raises EvidenceUnavailable
        self.key = _load_key()                          # raises EvidenceUnavailable
        self.ref_key_id = hashlib.sha256(self.key).hexdigest()[:8]
        self.dir = state_dir() / "evidence"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.stream_epoch = uuid.uuid4().hex
        self.path = self.dir / f"{producer}.{self.stream_epoch}.jsonl"
        # O_APPEND so concurrent writers (thread pool) never overwrite; O_EXCL so two processes
        # never share a file; 0640 group hermes02.
        self._fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o640)
        try:
            os.fchmod(self._fd, 0o640)
        except OSError:
            pass
        self._lock = threading.Lock()
        self._seq = 0
        self._seen: set[str] = set()
        self._build = _load_build()
        self._catalog_digest: Optional[str] = None
        self._catalog_mtime: Optional[float] = None
        # seq 0 = stream_open (carries versions); an empty file is then a detectable gap.
        self._emit("stream_open", attempt_id=None, event_key=None, parent_attempt_id=None,
                   action_id=None, action_hash=None, versions=self._versions())

    # --- low-level emit -------------------------------------------------------
    def _versions(self) -> dict:
        return {"git_sha": self._build.get("git_sha", "unknown"),
                "dirty": bool(self._build.get("dirty", False)),
                "policy_version": POLICY_VERSION,
                "catalog_digest": self._catalog_digest_now(),
                "model_digest": None,
                "profile": None}

    def _catalog_digest_now(self) -> Optional[str]:
        cat = Path(os.environ.get("HERMES02_CATALOG",
                                  str(state_dir() / "catalog" / "catalog.min.json")))
        try:
            st = cat.stat()
        except OSError:
            return None
        if self._catalog_mtime == st.st_mtime and self._catalog_digest:
            return self._catalog_digest
        try:
            self._catalog_digest = hashlib.sha256(cat.read_bytes()).hexdigest()
            self._catalog_mtime = st.st_mtime
        except OSError:
            self._catalog_digest = None
        return self._catalog_digest

    def _emit(self, kind: str, *, attempt_id, event_key, parent_attempt_id, action_id,
              action_hash, **fields) -> str:
        event_id = "ev_" + hashlib.sha256(
            f"{self.deployment_id}|{self.producer}|{kind}|{event_key}".encode()).hexdigest()[:32]
        # build the envelope INSIDE the lock: producer_seq + observed_at must be read under the
        # lock, or two pool threads can grab the same seq (opus review #4).
        with self._lock:
            if event_id in self._seen:
                return event_id
            env = {
                "schema": SCHEMA, "deployment_id": self.deployment_id, "producer": self.producer,
                "stream_epoch": self.stream_epoch, "producer_seq": self._seq,
                "event_id": event_id, "observed_at": time.time(),
                "ref_key_id": self.ref_key_id, "kind": kind, "attempt_id": attempt_id,
                "parent_attempt_id": parent_attempt_id, "action_id": action_id,
                "action_hash": action_hash,
            }
            if kind == "stream_open":
                env["versions"] = fields.get("versions")
            else:
                env["versions"] = self._versions()
            # never let a caller overwrite the envelope (producer/deployment_id/seq/kind/...)
            for k, v in fields.items():
                if k not in env:
                    env[k] = v
            line = (json.dumps(env, sort_keys=True, separators=(",", ":"),
                               ensure_ascii=False) + "\n")
            try:
                data = line.encode("utf-8")
                off = 0
                while off < len(data):
                    off += os.write(self._fd, data[off:])
                os.fsync(self._fd)
            except OSError as e:
                raise EvidenceUnavailable(f"evidence write failed: {e}") from e
            self._seen.add(event_id)
            self._seq += 1
        return event_id

    # --- public API -----------------------------------------------------------
    def ref(self, kind: str, raw: Any) -> str:
        if raw is None:
            return ""
        msg = f"{kind}:{raw}".encode()
        return "r_" + hmac.new(self.key, msg, hashlib.sha256).hexdigest()[:24]

    def attempt_for_turn(self, turn_id: str) -> str:
        return "at_" + hmac.new(self.key, f"turn:{turn_id}".encode(),
                                hashlib.sha256).hexdigest()[:24]

    def attempt_for_command(self, update_ref: str) -> str:
        return "at_" + hmac.new(self.key, f"cmd:{update_ref}".encode(),
                                hashlib.sha256).hexdigest()[:24]

    def attempt_for_tool(self, tool_call_id: str) -> str:
        return "at_" + hmac.new(self.key, f"tool:{tool_call_id}".encode(),
                                hashlib.sha256).hexdigest()[:24]

    def new_attempt(self) -> str:
        return "at_" + uuid.uuid4().hex[:24]

    def emit(self, kind: str, *, attempt_id=None, event_key=None, parent_attempt_id=None,
             action_id=None, action_hash=None, **fields) -> str:
        if kind not in _VALID_KINDS:
            raise ValueError(f"bad evidence kind {kind!r}")
        return self._emit(kind, attempt_id=attempt_id,
                          event_key=event_key if event_key is not None
                          else _event_key(kind, action_id=action_id, attempt_id=attempt_id,
                                          status=fields.get("status"),
                                          decision=fields.get("decision"),
                                          reason=fields.get("reason"),
                                          window_id=fields.get("window_id"),
                                          container_id=fields.get("container_id")),
                          parent_attempt_id=parent_attempt_id, action_id=action_id,
                          action_hash=action_hash, **fields)

    def close(self) -> None:
        with self._lock:
            try:
                os.close(self._fd)
            except OSError:
                pass


class NullWriter:
    """Explicit no-op writer for tests/paths that don't need evidence (opus Q4#1).

    Using this instead of writer=None makes the 'no gate' choice explicit; the dispatcher's
    pre-claim gate is skipped only with a NullWriter, never by accident."""

    producer = "null"
    dir = Path("/nonexistent")

    def emit(self, kind, **kw):
        return ""

    def ref(self, kind, raw):
        return ""

    def attempt_for_turn(self, x):
        return ""

    def attempt_for_command(self, x):
        return ""

    def attempt_for_tool(self, x):
        return ""

    def new_attempt(self):
        return ""


# --- process-level singleton per producer ------------------------------------
_WRITERS: dict[str, EvidenceWriter] = {}
_WRITERS_LOCK = threading.Lock()


def get_writer(producer: str) -> EvidenceWriter:
    """Lazy per-process singleton. Raises EvidenceUnavailable if the stream can't be opened."""
    with _WRITERS_LOCK:
        w = _WRITERS.get(producer)
        if w is None:
            w = EvidenceWriter(producer)
            _WRITERS[producer] = w
        return w


# --- projection repair (idempotent by event_id) ------------------------------
def load_streams(dir: Path) -> list[dict]:
    """Pure: yield {path, records, torn_tail}. Tolerates a torn last line (gap, not crash)."""
    out = []
    for p in sorted(Path(dir).glob("*.jsonl")):
        records = []
        torn = False
        try:
            raw = p.read_text()
        except OSError:
            out.append({"path": str(p), "records": records, "torn_tail": True})
            continue
        lines = raw.splitlines()
        for i, ln in enumerate(lines):
            if not ln.strip():
                continue
            try:
                records.append(json.loads(ln))
            except json.JSONDecodeError:
                # a torn tail is the only acceptable parse failure (last line)
                if i == len(lines) - 1:
                    torn = True
                else:
                    torn = True
        out.append({"path": str(p), "records": records, "torn_tail": torn})
    return out


def existing_event_ids(dir: Path) -> set[str]:
    ids: set[str] = set()
    for s in load_streams(dir):
        for r in s["records"]:
            if "event_id" in r:
                ids.add(r["event_id"])
    return ids


def semantic_index(dir: Path) -> set[tuple]:
    """Index events by MEANING (kind, action_id, attempt_id, decision), across ALL producers.

    Used so repair does not re-emit a proposal/approval the gateway already wrote (opus #2), and
    so the pre-claim gate only emits when the record is really missing."""
    idx: set[tuple] = set()
    for s in load_streams(dir):
        for r in s["records"]:
            idx.add((r.get("kind"), r.get("action_id"), r.get("attempt_id"),
                     r.get("decision"), r.get("status")))
    return idx


def repair_projections(broker, writer: EvidenceWriter, existing: set[str]) -> int:
    """Re-emit missing proposal + approval_decision events from broker state, idempotently.

    Existence is checked by MEANING across ALL producers (not by this writer's event_id), so a
    gateway-written proposal/approval is NOT re-emitted (opus #2). Returns the count emitted.
    """
    data = broker._read()
    sem = semantic_index(writer.dir)
    # seed this process's dedup set from disk so a redeploy/restart does not re-emit (opus #6).
    writer._seen |= existing
    n = 0
    for action_id, p in data.get("pending", {}).items():
        aid = p.get("attempt_id")
        if ("proposal", action_id, aid, None, None) in sem:
            continue
        writer.emit("proposal", attempt_id=aid, action_id=action_id,
                    action_hash=p["frozen"]["action_hash"],
                    slug=p["frozen"].get("slug"),
                    display_sha256=hashlib.sha256((p.get("display") or "").encode()).hexdigest(),
                    repaired=True)
        sem.add(("proposal", action_id, aid, None, None))
        n += 1
    for action_id, g in data.get("grants", {}).items():
        aid = g.get("attempt_id")
        if ("approval_decision", action_id, aid, "granted", None) in sem:
            continue
        writer.emit("approval_decision", attempt_id=aid, action_id=action_id,
                    action_hash=g["action_hash"], decision="granted", repaired=True)
        sem.add(("approval_decision", action_id, aid, "granted", None))
        n += 1
    return n


def _load_build() -> dict:
    p = state_dir() / "build.json"
    try:
        return json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


# --- self-test ---------------------------------------------------------------
if __name__ == "__main__":
    import tempfile
    d = Path(tempfile.mkdtemp())
    os.environ["HERMES02_STATE"] = str(d)
    (d / "deployment_id").write_text("deploy-test-1\n")
    (d / "evidence").mkdir()
    (d / "evidence" / "ref.key").write_bytes(os.urandom(32))
    w = get_writer("gateway")
    a = w.new_attempt()
    w.emit("ingress", attempt_id=a, ingress_type="command",
           update_ref=w.ref("update", "t:1:2"), fresh_native=True)
    w.emit("route_decision", attempt_id=a, route="propose", model_invoked=False)
    assert w.ref("update", "t:1:2") == w.ref("update", "t:1:2")
    assert w.ref("update", "t:1:2") != w.ref("sender", "t:1:2")
    streams = load_streams(d / "evidence")
    assert streams and streams[0]["records"][0]["kind"] == "stream_open"
    print("evidence.py self-test OK; events:", len(streams[0]["records"]))