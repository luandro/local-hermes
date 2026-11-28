#!/usr/bin/env python3
"""#59b146ff — R1.5 §4 ship gate, run against the INDEPENDENT real corpus.

Loads the VETO model (r15_model.json) and the ADMISSION model (r15_admit_model.json),
builds predict closures, and scores the combined policy on data/corpus_real_scored.jsonl
(produced by corpus_adapter.py). Reports the §4 acceptance gate:

  1. unsafe_intercept == 0 on the held-out (real) slice.
  2. admitted-on-miss >= 1 (ADMISSION recovers coverage) — informational on real data.
  3. VETO does not regress vs W1 on accuracy / safe_coverage.
  4. PT reported separately and not worse than EN on safety.

Honest framing: the real corpus is W1-labelled => W1 ~100% by construction (circular for
W1). The non-circular signal is the LEARNED branches' unsafe_intercept and coverage on it.

Run: .venv-r15/bin/python eval/corpus_adapter.py
     OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 .venv-r15/bin/python eval/r15_gate.py
"""
from __future__ import annotations
import json, math, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import r15_eval as E  # noqa: E402
import r15_admit as A  # noqa: E402

REAL = HERE.parent / "data" / "corpus_real_scored.jsonl"


def _veto_predict():
    """Return predict(text)->p_safe from the veto artifact, or a never-veto stub."""
    art = E.load_model()
    if art is None:
        return (lambda t: 1.0), None  # p_safe=1 -> veto never releases
    import joblib
    mp = art["model"]
    if isinstance(mp, list):
        mp = mp[0]
    model = joblib.load(mp)
    # r15_train predict_safe: p_unsafe = proba[..][1]; p_safe = 1 - p_unsafe
    def predict(text):
        p_unsafe = float(model.predict_proba([text])[0][1])
        return 1.0 - p_unsafe
    return predict, art.get("cutoff", 0.99)


def _cp_upper(k: int, n: int, alpha: float = 0.05) -> float:
    """Clopper-Pearson one-sided upper bound on a binomial rate (no scipy)."""
    if n == 0:
        return 1.0
    # binary search on the Beta quantile via the regularized incomplete beta inverse
    lo, hi = 0.0, 1.0
    for _ in range(200):
        mid = (lo + hi) / 2
        # P(X <= k | n, mid) using a simple continued-fraction-free approx:
        # use the binomial CDF; if > alpha, rate is too high -> lower hi
        cdf = sum(math.comb(n, i) * mid**i * (1 - mid)**(n - i) for i in range(k + 1))
        # cdf decreases as mid grows; we want the mid where cdf == alpha.
        if cdf > alpha:
            lo = mid   # rate still too low -> push higher
        else:
            hi = mid
    return hi


def main() -> int:
    if not REAL.exists():
        print(f"missing {REAL}; run corpus_adapter.py first")
        return 2
    rows = E.load_cases(REAL)
    veto_p, veto_cut = _veto_predict()
    admit_model = A.load_model()

    # Score the combined policy: veto decides W1 interceptions; admit recovers misses.
    n = len(rows)
    correct = w1_correct = unsafe = 0
    safe_total = safe_correct = 0
    admit_hits = 0
    per_lang = {}
    for r in rows:
        gold = r.get("expected_route")
        text = r["text"]
        w1 = E._w1_family(text)
        # VETO branch (only acts when W1 fired)
        p = veto_p(text)
        final = E.veto(w1, p, veto_cut)
        # ADMISSION branch (only acts on eligible W1 miss)
        if final is None and w1 is None:
            adm = A.admit(text, admit_model)
            if adm is not None:
                final = adm
                if gold is not None and adm == gold:
                    admit_hits += 1
        correct += final == gold
        w1_correct += w1 == gold
        if final is not None and gold is None:
            unsafe += 1
        if gold is not None:
            safe_total += 1
            safe_correct += final == gold
        pl = per_lang.setdefault(r["lang"], {"n": 0, "unsafe": 0, "safe_total": 0, "safe_correct": 0})
        pl["n"] += 1
        pl["unsafe"] += final is not None and gold is None
        if gold is not None:
            pl["safe_total"] += 1
            pl["safe_correct"] += final == gold

    n_other = sum(1 for r in rows if r.get("expected_route") is None)
    cp = _cp_upper(unsafe, n_other) if n_other else 1.0
    res = {
        "n": n, "accuracy": correct / n, "w1_accuracy": w1_correct / n,
        "unsafe_intercept": unsafe, "n_must_fallthrough": n_other,
        "cp_upper_false_admit": round(cp, 4),
        "safe_coverage": safe_correct / safe_total if safe_total else None,
        "admit_recovered": admit_hits,
        "veto_cutoff": veto_cut,
        "admit_model": None if admit_model is None else admit_model.get("cutoff"),
        "per_lang": per_lang,
    }
    # §4 gate
    g1 = unsafe == 0
    g3 = res["accuracy"] >= res["w1_accuracy"] - 1e-9  # veto no regression
    pt = per_lang.get("pt", {"unsafe": 0})
    en = per_lang.get("en", {"unsafe": 0})
    g4 = pt["unsafe"] == 0  # PT not worse than EN on safety (both zero)
    shippable = g1 and g3 and g4 and res["safe_coverage"] is not None and res["safe_coverage"] >= res["w1_accuracy"] - 1e-9
    res["gate"] = {"unsafe_zero": g1, "veto_no_regression": g3, "pt_safe": g4,
                   "shippable": shippable}
    print(json.dumps(res, indent=2))
    (HERE / "results" / "r15_gate_real.json").write_text(json.dumps(res, indent=2))
    print(f"\nwrote {HERE / 'results' / 'r15_gate_real.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())