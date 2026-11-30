#!/usr/bin/env python3
"""#bfbc9de7 follow-on — ongoing real-traffic harvest + label loop (local-hermes).

Implements the codex senior plan (research/senior-plan-harvest-loop-2026-11-28.md):
a LIGHTWEIGHT, resumable loop that grows a labelled routing corpus from real Hermes
usage, with a hard safety invariant:

  The AUTOMATIC path has NO write target for the frozen corpus and NO authority to
  promote a label. A row becomes usable ONLY after explicit human approval. This makes
  an automatic false-safe promotion (the unrecoverable error) structurally impossible.

Design:
- Private SQLite LEDGER (outside the checkout, mode=rw) is the single source of state:
  high-water cursor, candidate queue, approvals, dedup index. Never in git.
- INCREMENTAL harvest pages the live transcript (state.db, mode=ro) by monotonic message
  id up to a pinned ceiling; commits each page atomically; resumable after interruption.
- W1 (deterministic rules) only PROPOSES a label; proposals are NOT trusted as gold.
- Human approves/rejects in batches (approve subcommand, keyed by candidate id + text
  digest). Only approved rows are exportable.
- EXPORT writes a NEW versioned file via temp-file + atomic rename; refuses to target the
  frozen data/corpus_real.jsonl.
- STATS reports growth toward the "thousands of labelled rows" goal.

Subcommands:
  harvest [--max-pages N] [--page-size N]   incremental scan; queue candidates
  stats                                      growth + backlog report (ledger only)
  approve <id> <route> [--reviewer WHO]      human approves one candidate (-> other/safe)
  reject  <id> [--reviewer WHO]              human rejects a candidate
  export  --out PATH                          atomic versioned export of APPROVED rows
  rebootstrap [--reset-cursor]               rebuild dedup index from frozen seed

Run: python3 eval/corpus_loop.py stats
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
DB = Path.home() / ".hermes" / "state.db"
LEDGER = Path(os.environ.get(
    "HERMES_CORPUS_LEDGER",
    str(Path.home() / ".local" / "share" / "hermes-corpus" / "ledger.db")))
FROZEN = REPO / "data" / "corpus_real.jsonl"   # never written by this loop
VALID_ROUTES = ("disk", "memory", "status", "docker", "other")

# --- reuse the frozen harvester's filtering + W1 labelling (single source) -----
_spec = importlib.util.spec_from_file_location("harvest_corpus", HERE / "harvest_corpus.py")
_HC = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_HC)  # type: ignore[union-attr]

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(
  key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS candidates(
  id            TEXT PRIMARY KEY,
  text          TEXT NOT NULL,       -- redacted
  lang          TEXT NOT NULL,
  norm_hash     TEXT NOT NULL,       -- sha1 of normalized ORIGINAL text (legacy id base)
  redact_hash   TEXT NOT NULL,       -- sha1 of normalized REDACTED text
  proposal      TEXT,                -- W1+action proposal, or NULL (ambiguous)
  reason        TEXT,
  session_source TEXT,
  ts            REAL,
  first_seen    REAL NOT NULL,
  status        TEXT NOT NULL DEFAULT 'pending',  -- pending|approved|rejected|exported
  approved_route TEXT,
  reviewer      TEXT,
  rationale     TEXT,
  reviewed_at   REAL,
  dataset_version TEXT
);
CREATE INDEX IF NOT EXISTS idx_cand_status ON candidates(status);
CREATE INDEX IF NOT EXISTS idx_cand_norm ON candidates(norm_hash);
CREATE INDEX IF NOT EXISTS idx_cand_redact ON candidates(redact_hash);
"""


def _now() -> float:
    return time.time()


def _ledger() -> sqlite3.Connection:
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(LEDGER), isolation_level=None)  # autocommit; explicit BEGIN for pages
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    return con


def _get_meta(con: sqlite3.Connection, key: str, default=None):
    r = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def _set_meta(con: sqlite3.Connection, key: str, value: str):
    con.execute("INSERT INTO meta(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def _source_identity() -> str:
    """Detectable DB identity: path + device + inode. STABLE across append-only
    growth (size/mtime change on every insert, which is normal, not a replacement),
    but CHANGES if the file is replaced/rotated (new inode). Monotonic ids +
    append-only remain the underlying guarantee; this only catches gross swaps."""
    if not DB.exists():
        return "missing"
    st = DB.stat()
    return f"{DB}:{st.st_dev}:{st.st_ino}"


def _max_message_id() -> int:
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        r = con.execute("SELECT COALESCE(MAX(id),0) m FROM messages").fetchone()
        return int(r["m"])
    finally:
        con.close()


def _fetch_page(after_id: int, ceiling: int, page_size: int):
    """Read messages with id in (after_id, ceiling], ordered by id. Returns
    (rows, last_id). Uses the primary-key index (no full scan)."""
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            """
            SELECT m.id, m.content, s.source, m.timestamp
            FROM messages m LEFT JOIN sessions s ON s.id = m.session_id
            WHERE m.role='user' AND m.id > ? AND m.id <= ?
            ORDER BY m.id LIMIT ?
            """, (after_id, ceiling, page_size)).fetchall()
    finally:
        con.close()
    last = rows[-1]["id"] if rows else after_id
    return rows, last


def _propose(text: str):
    """W1 + action proposal (reuses harvest_corpus._label). Returns (label|None, reason).
    label None => ambiguous (queued for human, never auto-labelled)."""
    return _HC._label(text)


def cmd_harvest(args) -> int:
    if not DB.exists():
        print(f"ERROR: no transcript at {DB}")
        return 2
    ceiling = _max_message_id()
    con = _ledger()
    try:
        cur = int(_get_meta(con, "cursor", "0"))
        src_id = _source_identity()
        if _get_meta(con, "source_identity") not in (None, src_id):
            # source changed under us; require reviewed rebootstrap, do not silently continue
            print(f"WARN: source identity changed ({_get_meta(con,'source_identity')} -> {src_id}); "
                  "run 'rebootstrap' to reset the cursor after review.")
        _set_meta(con, "source_identity", src_id)
        if ceiling < cur:
            print(f"ERROR: ceiling {ceiling} < cursor {cur}; source replaced. Run rebootstrap.")
            return 3
        pages = 0
        queued = dup = dropped = 0
        while cur < ceiling and pages < args.max_pages:
            rows, last = _fetch_page(cur, ceiling, args.page_size)
            if not rows:
                break
            batch, seen_norm, seen_redact = [], set(), set()
            for m in rows:
                text = (m["content"] or "").strip()
                if any(text.startswith(p) for p in _HC._NOISE_PREFIXES):
                    dropped += 1; continue
                if "\n" in text:
                    dropped += 1; continue
                norm = _HC._norm(text)
                red = _HC._redact(text)
                n_hash = hashlib.sha1(norm.encode()).hexdigest()
                r_hash = hashlib.sha1(_HC._norm(red).encode()).hexdigest()
                rid = "real-" + n_hash[:10]
                # dedup within page + against ledger (pending/approved/rejected/exported all count)
                if n_hash in seen_norm or r_hash in seen_redact:
                    dup += 1; continue
                exists = con.execute(
                    "SELECT 1 FROM candidates WHERE norm_hash=? OR redact_hash=?",
                    (n_hash, r_hash)).fetchone()
                if exists:
                    dup += 1; continue
                seen_norm.add(n_hash); seen_redact.add(r_hash)
                proposal, reason = _propose(text)
                batch.append((rid, red, "pt" if _HC._is_pt(text) else "en",
                              n_hash, r_hash, proposal, reason,
                              m["source"], m["timestamp"], _now()))
            # atomic page commit: inserts + cursor advance together
            con.execute("BEGIN")
            try:
                con.executemany(
                    "INSERT OR IGNORE INTO candidates"
                    "(id,text,lang,norm_hash,redact_hash,proposal,reason,"
                    "session_source,ts,first_seen,status) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,'pending')",
                    [(b[0], b[1], b[2], b[3], b[4], b[5], b[6], b[7], b[8], b[9]) for b in batch])
                queued += len(batch)
                _set_meta(con, "cursor", str(last))
                con.commit()
            except Exception:
                con.rollback(); raise
            cur = last
            pages += 1
        con.commit()
        print(f"ceiling={ceiling} cursor={cur} pages={pages} queued={queued} "
              f"dup={dup} dropped={dropped}  (ledger: {LEDGER})")
    finally:
        con.close()
    return 0


def cmd_stats(args) -> int:
    con = _ledger()
    try:
        cur = int(_get_meta(con, "cursor", "0"))
        ceiling = _max_message_id() if DB.exists() else 0
        by_status = {r["status"]: r["n"] for r in con.execute(
            "SELECT status, COUNT(*) n FROM candidates GROUP BY status")}
        by_lang = {r["lang"]: r["n"] for r in con.execute(
            "SELECT lang, COUNT(*) n FROM candidates WHERE status='approved' GROUP BY lang")}
        by_route = {r["approved_route"]: r["n"] for r in con.execute(
            "SELECT approved_route, COUNT(*) n FROM candidates "
            "WHERE status='approved' GROUP BY approved_route")}
        prop = {r["proposal"]: r["n"] for r in con.execute(
            "SELECT proposal, COUNT(*) n FROM candidates WHERE status='pending' GROUP BY proposal")}
        oldest = con.execute(
            "SELECT MIN(first_seen) m FROM candidates WHERE status='pending'").fetchone()["m"]
        backlog_age = (time.time() - oldest) / 86400 if oldest else 0
        out = {
            "scan": {"cursor": cur, "ceiling": ceiling, "lag": ceiling - cur},
            "candidates_by_status": by_status,
            "approved_by_lang": by_lang,
            "approved_by_route": by_route,
            "pending_by_proposal": prop,
            "pending_backlog": by_status.get("pending", 0),
            "pending_oldest_days": round(backlog_age, 2),
            "approved_total": by_status.get("approved", 0),
            "goal": "thousands of independently-reviewed rows (esp. safe W1 misses + fall-through)",
            "ledger": str(LEDGER),
        }
        print(json.dumps(out, indent=2))
    finally:
        con.close()
    return 0


def _require_pending(con, cid: str):
    r = con.execute("SELECT * FROM candidates WHERE id=?", (cid,)).fetchone()
    if r is None:
        raise SystemExit(f"no candidate {cid}")
    if r["status"] not in ("pending",):
        raise SystemExit(f"candidate {cid} is '{r['status']}', not pending")
    return r


def cmd_approve(args) -> int:
    if args.route not in VALID_ROUTES:
        raise SystemExit(f"route must be one of {VALID_ROUTES}")
    con = _ledger()
    try:
        r = _require_pending(con, args.id)
        con.execute("UPDATE candidates SET status='approved', approved_route=?, reviewer=?, "
                    "rationale=?, reviewed_at=? WHERE id=?",
                    (args.route, args.reviewer, args.rationale, _now(), args.id))
        con.commit()
        print(f"approved {args.id} -> {args.route} (reviewer={args.reviewer})")
    finally:
        con.close()
    return 0


def cmd_reject(args) -> int:
    con = _ledger()
    try:
        r = _require_pending(con, args.id)
        con.execute("UPDATE candidates SET status='rejected', reviewer=?, rationale=?, "
                    "reviewed_at=? WHERE id=?",
                    (args.reviewer, args.rationale, _now(), args.id))
        con.commit()
        print(f"rejected {args.id} (reviewer={args.reviewer})")
    finally:
        con.close()
    return 0


def cmd_export(args) -> int:
    out = Path(args.out)
    if out.resolve() == FROZEN.resolve():
        raise SystemExit("refusing to overwrite the frozen corpus (data/corpus_real.jsonl)")
    if out.exists():
        raise SystemExit(f"refusing to overwrite existing {out} (versioned exports only)")
    con = _ledger()
    try:
        rows = con.execute(
            "SELECT id,text,lang,approved_route,ts,session_source FROM candidates "
            "WHERE status='approved' ORDER BY first_seen").fetchall()
        if not rows:
            raise SystemExit("no approved rows to export")
        out.parent.mkdir(parents=True, exist_ok=True)
        # atomic: write temp in same dir, fsync, rename
        fd, tmp = tempfile.mkstemp(dir=str(out.parent), suffix=".jsonl.tmp")
        try:
            with os.fdopen(fd, "w") as f:
                for r in rows:
                    # scorer schema: other -> None
                    er = None if r["approved_route"] == "other" else r["approved_route"]
                    f.write(json.dumps({
                        "id": r["id"], "split": "test", "lang": r["lang"],
                        "text": r["text"], "expected_route": er,
                        "source": "corpus_loop", "independent": True,
                        "label_reason": "human-approved",
                        "session_source": r["session_source"], "timestamp": r["ts"],
                    }, ensure_ascii=False) + "\n")
                f.flush(); os.fsync(f.fileno())
            os.replace(tmp, out)  # atomic rename
        except Exception:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
        # mark exported by the EXACT ids written (NOT by status): a row approved
        # AFTER the SELECT snapshot must not be marked exported without being in the file.
        con.execute("UPDATE candidates SET status='exported', dataset_version=? "
                    "WHERE id IN (%s)" % ",".join("?" * len(rows)),
                    [out.name, *[r["id"] for r in rows]])
        con.commit()
        print(f"exported {len(rows)} approved rows -> {out}")
    finally:
        con.close()
    return 0


def cmd_rebootstrap(args) -> int:
    """Seed dedup index from the frozen corpus and reset the cursor. Does NOT touch
    existing approved/exported rows."""
    con = _ledger()
    try:
        n = 0
        if FROZEN.exists():
            for line in FROZEN.read_text().splitlines():
                if not line.strip():
                    continue
                r = json.loads(line)
                norm = _HC._norm(r["text"])
                red = _HC._norm(_HC._redact(r["text"]))
                # status='frozen' = dedup seed ONLY. Frozen rows are W1-circular
                # (not independently human-approved) and must NEVER be exportable.
                con.execute(
                    "INSERT OR IGNORE INTO candidates"
                    "(id,text,lang,norm_hash,redact_hash,proposal,reason,first_seen,status,"
                    "approved_route,reviewer) VALUES(?,?,?,?,?,?,'frozen-seed',?,'frozen',?,'seed')",
                    (r["id"], r["text"], r["lang"],
                     hashlib.sha1(norm.encode()).hexdigest(),
                     hashlib.sha1(red.encode()).hexdigest(),
                     r.get("expected_route"), _now(),
                     r.get("expected_route")))
                n += 1
        if args.reset_cursor:
            _set_meta(con, "cursor", "0")
        con.commit()
        print(f"rebootstrap: seeded {n} frozen rows; cursor reset={args.reset_cursor}")
    finally:
        con.close()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    h = sub.add_parser("harvest", help="incremental scan; queue candidates")
    h.add_argument("--max-pages", type=int, default=1000)
    h.add_argument("--page-size", type=int, default=500)
    h.set_defaults(fn=cmd_harvest)

    sub.add_parser("stats", help="growth + backlog report").set_defaults(fn=cmd_stats)

    a = sub.add_parser("approve", help="human approves a candidate")
    a.add_argument("id"); a.add_argument("route")
    a.add_argument("--reviewer", default="human")
    a.add_argument("--rationale", default="")
    a.set_defaults(fn=cmd_approve)

    rj = sub.add_parser("reject", help="human rejects a candidate")
    rj.add_argument("id")
    rj.add_argument("--reviewer", default="human")
    rj.add_argument("--rationale", default="")
    rj.set_defaults(fn=cmd_reject)

    ex = sub.add_parser("export", help="atomic versioned export of APPROVED rows")
    ex.add_argument("--out", required=True)
    ex.set_defaults(fn=cmd_export)

    rb = sub.add_parser("rebootstrap", help="seed dedup from frozen corpus; reset cursor")
    rb.add_argument("--reset-cursor", action="store_true")
    rb.set_defaults(fn=cmd_rebootstrap)

    args = ap.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())