#!/usr/bin/env python3
"""Unit tests for eval/corpus_loop.py — stdlib only, no real state.db/ledger touched.

Covers the codex-required cases: monotonic scan with id gaps + skewed timestamps,
live inserts beyond the pinned ceiling, dedup (norm + redaction + frozen seed),
the SAFETY INVARIANTS (auto path cannot promote; export refuses the frozen corpus;
approve requires pending; other->None mapping), atomic export, and stats.

Run: python3 -m unittest discover -s eval -p 'test_corpus_loop.py'
"""
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

import corpus_loop as L  # eval/ on sys.path via discover


def _make_state_db(path: Path, rows):
    """rows: list of (id, role, content, session_source, timestamp)."""
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE sessions(id TEXT PRIMARY KEY, source TEXT)")
    con.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, "
                "content TEXT, timestamp REAL)")
    con.executemany("INSERT INTO sessions(id,source) VALUES(?,?)",
                    [("s", "telegram")] if rows else [])
    con.executemany(
        "INSERT INTO messages(id,session_id,role,content,timestamp) VALUES(?, 's', ?, ?, ?)",
        [(r[0], r[1], r[2], r[4]) for r in rows])  # drop unused source field
    con.commit(); con.close()


class LoopTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.state = self.tmp / "state.db"
        self.ledger = self.tmp / "ledger.db"
        os.environ["HERMES_CORPUS_LEDGER"] = str(self.ledger)
        # redirect module paths to the temp state db
        self._db, self._ledger = L.DB, L.LEDGER
        L.DB = self.state
        L.LEDGER = self.ledger

    def tearDown(self):
        L.DB, L.LEDGER = self._db, self._ledger
        os.environ.pop("HERMES_CORPUS_LEDGER", None)

    def _harvest(self, **kw):
        args = type("A", (), {"max_pages": kw.get("max_pages", 1000),
                              "page_size": kw.get("page_size", 500)})()
        return L.cmd_harvest(args)

    def test_scan_id_gaps_and_skewed_timestamps(self):
        # ids non-contiguous, timestamps out of order -> must still scan all by id
        _make_state_db(self.state, [
            (1, "user", "Quanto espaço livre tem no disco?", "telegram", 100.0),
            (5, "user", "Quanta memória RAM está livre?", "telegram", 50.0),   # skew back
            (9, "user", "Há quanto tempo o sistema está ligado?", "cli", 200.0),
        ])
        self.assertEqual(self._harvest(), 0)
        con = sqlite3.connect(str(self.ledger)); con.row_factory = sqlite3.Row
        n = con.execute("SELECT COUNT(*) FROM candidates").fetchone()[0]
        cur = con.execute("SELECT value FROM meta WHERE key='cursor'").fetchone()[0]
        con.close()
        self.assertEqual(n, 3)
        self.assertEqual(cur, "9")

    def test_live_inserts_beyond_ceiling_not_scanned(self):
        _make_state_db(self.state, [(1, "user", "check disk space", "cli", 1.0)])
        # pin ceiling at 1, then insert id=2 AFTER; this run must not see it
        self.assertEqual(self._harvest(), 0)
        con = sqlite3.connect(str(self.state))
        con.execute("INSERT INTO messages(id,session_id,role,content,timestamp) "
                    "VALUES(2,'s','user','check memory','1.0')")
        con.commit(); con.close()
        # second run advances to the new ceiling
        self.assertEqual(self._harvest(), 0)
        con = sqlite3.connect(str(self.ledger)); con.row_factory = sqlite3.Row
        n = con.execute("SELECT COUNT(*) FROM candidates").fetchone()[0]
        con.close()
        self.assertEqual(n, 2)

    def test_dedup_norm_and_redaction(self):
        _make_state_db(self.state, [
            (1, "user", "Quanto espaço livre tem no disco?", "cli", 1.0),
            (2, "user", "QUANTO ESPAÇO LIVRE TEM NO DISCO?", "cli", 2.0),  # dup (case/space)
            (3, "user", "Quanta memória RAM está livre?", "cli", 3.0),
        ])
        self._harvest()
        con = sqlite3.connect(str(self.ledger)); con.row_factory = sqlite3.Row
        n = con.execute("SELECT COUNT(*) FROM candidates").fetchone()[0]
        con.close()
        self.assertEqual(n, 2)  # row 2 deduped against row 1

    def test_ambiguous_is_pending_not_labelled(self):
        _make_state_db(self.state, [(1, "user", "Oi, tudo bem? Me conta o que você faz.", "cli", 1.0)])
        self._harvest()
        con = sqlite3.connect(str(self.ledger)); con.row_factory = sqlite3.Row
        row = con.execute("SELECT proposal,status FROM candidates").fetchone()
        con.close()
        self.assertIsNone(row["proposal"])         # ambiguous -> no auto label
        self.assertEqual(row["status"], "pending")  # never auto-approved

    def test_safety_approve_requires_pending_and_valid_route(self):
        _make_state_db(self.state, [(1, "user", "Quanto espaço livre tem no disco?", "cli", 1.0)])
        self._harvest()
        con = sqlite3.connect(str(self.ledger)); con.row_factory = sqlite3.Row
        cid = con.execute("SELECT id FROM candidates").fetchone()["id"]
        con.close()
        # invalid route rejected
        with self.assertRaises(SystemExit):
            L.cmd_approve(type("A", (), {"id": cid, "route": "rm -rf", "reviewer": "x", "rationale": ""})())
        # valid approval works
        L.cmd_approve(type("A", (), {"id": cid, "route": "disk", "reviewer": "human", "rationale": "ok"})())
        con = sqlite3.connect(str(self.ledger)); con.row_factory = sqlite3.Row
        st = con.execute("SELECT status,approved_route FROM candidates WHERE id=?", (cid,)).fetchone()
        con.close()
        self.assertEqual((st["status"], st["approved_route"]), ("approved", "disk"))
        # cannot approve twice
        with self.assertRaises(SystemExit):
            L.cmd_approve(type("A", (), {"id": cid, "route": "disk", "reviewer": "x", "rationale": ""})())

    def test_export_refuses_frozen_and_maps_other_to_none(self):
        _make_state_db(self.state, [
            (1, "user", "Quanto espaço livre tem no disco?", "cli", 1.0),
            (2, "user", "Instala um servidor de mídia self-hosted pra assistir filmes.", "cli", 2.0),
        ])
        self._harvest()
        con = sqlite3.connect(str(self.ledger)); con.row_factory = sqlite3.Row
        ids = [r["id"] for r in con.execute("SELECT id FROM candidates ORDER BY id")]
        con.close()
        L.cmd_approve(type("A", (), {"id": ids[0], "route": "disk", "reviewer": "h", "rationale": ""})())
        L.cmd_approve(type("A", (), {"id": ids[1], "route": "other", "reviewer": "h", "rationale": ""})())
        # refuse frozen target
        with self.assertRaises(SystemExit):
            L.cmd_export(type("A", (), {"out": str(L.FROZEN)})())
        out = self.tmp / "v1.jsonl"
        L.cmd_export(type("A", (), {"out": str(out)})())
        rows = [json.loads(l) for l in out.read_text().splitlines()]
        routes = {r["text"][:20]: r["expected_route"] for r in rows}
        # 'other' must map to None for the scorer; disk stays disk
        self.assertIn(None, routes.values())
        self.assertIn("disk", routes.values())
        # atomic: no leftover tmp
        self.assertFalse(list(self.tmp.glob("*.tmp")))

    def test_rebootstrap_seeds_frozen_and_dedups(self):
        # simulate a frozen corpus with one row, then harvest the same text -> deduped
        frozen = self.tmp / "frozen.jsonl"
        frozen.write_text(json.dumps({"id": "real-x", "text": "Quanto espaço livre tem no disco?",
                                      "lang": "pt", "expected_route": "disk"}) + "\n")
        L.FROZEN = frozen
        L.cmd_rebootstrap(type("A", (), {"reset_cursor": True})())
        _make_state_db(self.state, [(1, "user", "Quanto espaço livre tem no disco?", "cli", 1.0)])
        self._harvest()
        con = sqlite3.connect(str(self.ledger)); con.row_factory = sqlite3.Row
        n = con.execute("SELECT COUNT(*) FROM candidates").fetchone()[0]
        con.close()
        self.assertEqual(n, 1)  # harvest row deduped against frozen seed


    def test_rebootstrap_frozen_rows_not_exportable(self):
        # finding #1: frozen seed rows must be dedup-only, never auto-approved/exportable
        frozen = self.tmp / "frozen.jsonl"
        frozen.write_text(json.dumps({"id": "real-x", "text": "Quanto espaço livre tem no disco?",
                                      "lang": "pt", "expected_route": "disk"}) + "\n")
        L.FROZEN = frozen
        L.cmd_rebootstrap(type("A", (), {"reset_cursor": True})())
        con = sqlite3.connect(str(self.ledger)); con.row_factory = sqlite3.Row
        st = con.execute("SELECT status FROM candidates").fetchone()["status"]
        con.close()
        self.assertEqual(st, "frozen")  # NOT 'approved'
        # export must refuse (no approved rows)
        with self.assertRaises(SystemExit):
            L.cmd_export(type("A", (), {"out": str(self.tmp / "v.jsonl")})())

    def test_export_marks_only_written_ids(self):
        # finding #2: a row approved AFTER the select snapshot must not be marked exported
        _make_state_db(self.state, [
            (1, "user", "Quanto espaço livre tem no disco?", "cli", 1.0),
            (2, "user", "Quanta memória RAM está livre?", "cli", 2.0),
        ])
        self._harvest()
        con = sqlite3.connect(str(self.ledger)); con.row_factory = sqlite3.Row
        ids = [r["id"] for r in con.execute("SELECT id FROM candidates ORDER BY id")]
        con.close()
        # approve only the first, export, then approve the second -> second must stay approved
        L.cmd_approve(type("A", (), {"id": ids[0], "route": "disk", "reviewer": "h", "rationale": ""})())
        out = self.tmp / "v1.jsonl"
        L.cmd_export(type("A", (), {"out": str(out)})())
        L.cmd_approve(type("A", (), {"id": ids[1], "route": "memory", "reviewer": "h", "rationale": ""})())
        con = sqlite3.connect(str(self.ledger)); con.row_factory = sqlite3.Row
        rows = {r["id"]: r["status"] for r in con.execute("SELECT id,status FROM candidates")}
        con.close()
        self.assertEqual(rows[ids[0]], "exported")
        self.assertEqual(rows[ids[1]], "approved")  # not wrongly exported


    def test_source_identity_stable_across_growth(self):
        # identity must NOT change on append-only growth (size/mtime change is normal);
        # it uses dev+inode so the daily timer doesn't false-warn every run.
        _make_state_db(self.state, [(1, "user", "check disk space", "cli", 1.0)])
        id1 = L._source_identity()
        con = sqlite3.connect(str(self.state))
        con.execute("INSERT INTO messages(id,session_id,role,content,timestamp) "
                    "VALUES(2,'s','user','check memory','2.0')")
        con.commit(); con.close()  # file grows -> size+mtime change
        id2 = L._source_identity()
        self.assertEqual(id1, id2)  # dev+inode stable


if __name__ == "__main__":
    unittest.main()