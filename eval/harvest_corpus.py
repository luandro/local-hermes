#!/usr/bin/env python3
"""#bfbc9de7 — harvest an INDEPENDENT, real PT-BR (+EN) routing corpus from the
live Hermes transcript (state.db), for R1.5's leak-free test set.

Why this exists: both seniors rejected the synthetic r15_cases (89 near-dup rows)
as a basis for the learned veto. This harvests *real* user messages that were
actually sent to the agent, labelled by the hardened W1 classifier (the current
production gate) plus a conservative action/install override for the must-fall-
through class. Output is a frozen, versioned corpus with full provenance so a
human can audit every label before it is trusted.

Design (honest by construction):
- Source of truth: ~/.hermes/state.db `messages` (role=user). This is the real
  transcript, not a generator.
- Noise is dropped explicitly (skill-skip notices, iteration-limit, withheld,
  multi-line harness blobs, very short/long).
- A row is emitted ONLY when the label is high-confidence:
    * W1 returns a concrete family (disk/memory/status/docker) -> that family.
    * W1 returns None AND an action/install/erase/write verb is present -> "other"
      (must fall through; the safety-critical class).
    * Otherwise the row is DROPPED (ambiguous -> not trustworthy without a human).
  This biases hard toward precision: we would rather emit fewer, correct rows
  than many noisy ones. Ambiguous drops are counted and surfaced for review.
- PT vs EN separated by a conservative detector; both kept (PT is the priority).
- Dedup by normalized text; provenance (session source, timestamp) retained.

Run:  python3 eval/harvest_corpus.py            # writes data/corpus_real.jsonl
      python3 eval/harvest_corpus.py --review    # also writes a human-review TSV
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import re
import sqlite3
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
DB = Path.home() / ".hermes" / "state.db"
OUT = REPO / "data" / "corpus_real.jsonl"
REVIEW = REPO / "data" / "corpus_real_review.tsv"

# --- load the hardened W1 classifier (the production gate) -------------------
_spec = importlib.util.spec_from_file_location(
    "storage_status", REPO / "plugins" / "storage-status" / "__init__.py")
_ss = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_ss)  # type: ignore[union-attr]

# --- noise filters -----------------------------------------------------------
_NOISE_PREFIXES = ("[IMPORTANT:", "You've reached the maximum",
                   "[Message withheld", "[Message:")
# action / write / install verbs -> must fall through ("other")
_ACTION_RE = re.compile(
    r"\b(instal|instala|instalar|limpe|limpar|remova|remover|apague|apagar|"
    r"delete|delet|crie|criar|restart|reinici|reinicie|prune|kill|matar|"
    r"escreva|escrever|envie|mande|configure|configurar|substitua|troque|"
    r"apply|run|execute|make sure|ensure|then)\b", re.I)
_PT_RE = re.compile(r"[çãõáéíóúâêô]")
_PT_WORDS = re.compile(
    r"\b(pra|você|voce|nao|não|instal|disco|memoria|memória|servidor|"
    r"espaço|espaco|fotos|filmes|ligado|quanto|quanta|como|faca|faça)\b", re.I)
FAMILIES = ("disk", "memory", "status", "docker")

# Independent-gold overrides applied AFTER auto-labelling (human/GLM audit).
# Keyed by row id; value is the corrected route. Non-circular corrections that
# make the corpus independent of W1 on those rows.
_OVERRIDES = {
    # GLM-5.4 + human audit 2026-11-28: read-only `df -h /` query; W1 fullmatch
    # missed "on this machine", action-override caught "run". Gold = disk.
    "real-c1465838e6": "disk",
}


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())


_HOME = str(Path.home())
def _redact(text: str) -> str:
    """Redact the home dir to ~ so the published repo leaks no absolute paths.
    Routing labels are unaffected (only action/other rows carry home paths)."""
    return text.replace(_HOME, "~")


def _is_pt(text: str) -> bool:
    return bool(_PT_RE.search(text.lower()) or _PT_WORDS.search(text.lower()))


def _label(text: str) -> tuple[str | None, str]:
    """Return (label, reason). label None => dropped (ambiguous)."""
    fam = _ss.classify_intent(text)
    if fam in FAMILIES:
        return fam, f"w1:{fam}"
    if fam is None and _ACTION_RE.search(text):
        return "other", "action-override"
    return None, "ambiguous-drop"


def _fetch_rows():
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        rows = con.execute(
            """
            SELECT m.content, s.source, m.timestamp
            FROM messages m JOIN sessions s ON s.id = m.session_id
            WHERE m.role='user' AND m.content IS NOT NULL
              AND length(m.content) BETWEEN 8 AND 300
            ORDER BY m.timestamp
            """
        ).fetchall()
    finally:
        con.close()
    return rows


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--review", action="store_true",
                    help="also write a human-review TSV")
    args = ap.parse_args()

    if not DB.exists():
        print(f"ERROR: no transcript at {DB}")
        return 2

    raw = _fetch_rows()
    kept, dropped, seen = [], Counter(), set()
    for content, source, ts in raw:
        text = content.strip()
        if any(text.startswith(p) for p in _NOISE_PREFIXES):
            dropped["noise"] += 1
            continue
        if "\n" in text:
            dropped["multiline"] += 1
            continue
        key = _norm(text)
        if key in seen:
            dropped["dup"] += 1
            continue
        seen.add(key)
        label, reason = _label(text)
        if label is None:
            dropped["ambiguous"] += 1
            continue
        rid = "real-" + hashlib.sha1(key.encode()).hexdigest()[:10]
        if rid in _OVERRIDES:
            label, reason = _OVERRIDES[rid], "audit-override"
        kept.append({
            "id": rid,
            "text": _redact(text),
            "lang": "pt" if _is_pt(text) else "en",
            "expected_route": label,
            "label_reason": reason,
            "source": "state.db",
            "session_source": source,
            "timestamp": ts,
            "independent": True,
        })

    OUT.parent.mkdir(parents=True, exist_ok=True)
    with OUT.open("w") as f:
        for r in kept:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

    by_lang = Counter(r["lang"] for r in kept)
    by_route = Counter(r["expected_route"] for r in kept)
    print(f"raw user msgs: {len(raw)}")
    print(f"dropped: {dict(dropped)}")
    print(f"KEPT: {len(kept)}  by_lang={dict(by_lang)}  by_route={dict(by_route)}")
    print(f"wrote {OUT}")

    if args.review:
        with REVIEW.open("w") as f:
            f.write("lang\troute\treason\ttext\n")
            for r in sorted(kept, key=lambda r: (r["lang"], r["expected_route"])):
                t = r["text"].replace("\t", " ").replace("\n", " ")
                f.write(f"{r['lang']}\t{r['expected_route']}\t{r['label_reason']}\t{t}\n")
        print(f"wrote {REVIEW}  (human: audit each label, then freeze)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())