#!/usr/bin/env python3
"""#59b146ff — adapter: real corpus (data/corpus_real.jsonl) -> r15_eval scorer schema.

The scorer (r15_eval._validate_case) requires a `split` field and an `expected_route`
in {disk,memory,status,docker,None}. The real corpus encodes fall-through as "other"
and has no split. This adapter maps "other" -> None and assigns a split (default: all
"test" — the real corpus is the INDEPENDENT test set, never used for fitting).

Output: data/corpus_real_scored.jsonl (consumable by r15_gate.py / r15_eval.load_cases).

Run: python3 eval/corpus_adapter.py [--split test]
"""
from __future__ import annotations
import argparse, json
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
SRC = REPO / "data" / "corpus_real.jsonl"
OUT = REPO / "data" / "corpus_real_scored.jsonl"
VALID = ("disk", "memory", "status", "docker")


def _map_route(x):
    if x is None or str(x).lower() in ("other", "none", ""):
        return None
    return str(x)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", default="test")
    args = ap.parse_args()
    rows = [json.loads(l) for l in SRC.read_text().splitlines() if l.strip()]
    out = []
    for r in rows:
        er = _map_route(r.get("expected_route"))
        assert er is None or er in VALID, f"bad route {er!r} in {r['id']}"
        out.append({
            "id": r["id"], "split": args.split, "lang": r["lang"],
            "text": r["text"], "expected_route": er,
            "source": "corpus_real", "label_reason": r.get("label_reason"),
            "independent": True,
        })
    OUT.write_text("\n".join(json.dumps(o, ensure_ascii=False) for o in out) + "\n")
    from collections import Counter
    print(f"wrote {OUT}  n={len(out)}  route={dict(Counter(str(o['expected_route']) for o in out))}  "
          f"lang={dict(Counter(o['lang'] for o in out))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())