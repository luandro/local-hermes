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


def _binom_cdf(k: int, n: int, p: float) -> float:
    """P(X <= k | n, p) in log-space (avoids overflow for large n where
    math.comb(n,i)*p**i*(1-p)**(n-i) overflows/underflows)."""
    if k < 0:
        return 0.0
    if k >= n:
        return 1.0
    if p <= 0.0:
        return 1.0
    if p >= 1.0:
        return 0.0
    logp, logq = math.log(p), math.log1p(-p)
    total = 0.0
    for i in range(k + 1):
        logc = (math.lgamma(n + 1) - math.lgamma(i + 1) - math.lgamma(n - i + 1))
        total += math.exp(logc + i * logp + (n - i) * logq)
    return min(1.0, total)


def _cp_upper(k: int, n: int, alpha: float = 0.05) -> float:
    """Clopper-Pearson one-sided (1-alpha) upper bound on a binomial rate (no scipy).
    Solves P(X <= k | n, p) = alpha for p. The CDF decreases as p grows, so when
    cdf > alpha the true rate is above mid -> raise lo; else lower hi."""
    if n <= 0:
        return 1.0               # no evidence -> conservative 1.0
    if k < 0:
        k = 0
    if k >= n:
        return 1.0
    lo, hi = 0.0, 1.0
    for _ in range(200):
        mid = (lo + hi) / 2
        if _binom_cdf(k, n, mid) > alpha:
            lo = mid
        else:
            hi = mid
    return hi


def main() -> int:
    if not REAL.exists():
        print(f"missing {REAL}; run corpus_adapter.py first")
        return 2
    rows = E.load_cases(REAL)
    # EVIDENCE INTEGRITY (codex blocker #2): the CP bound is only valid on
    # independent held-out trials. Reject anything that could inflate the evidence:
    #  - non-test splits (train/calibration/tune are fitting data, not held-out)
    #  - duplicate trial ids or texts (repeating one row N times is not N trials)
    bad_split = [r["id"] for r in rows if r.get("split") != "test"]
    if bad_split:
        raise SystemExit(f"refusing non-test rows in the evidence set: {bad_split[:5]}")
    seen_ids, seen_text = set(), set()
    dups = []
    for r in rows:
        t = E._normalize(r["text"])
        if r["id"] in seen_ids or t in seen_text:
            dups.append(r["id"])
        seen_ids.add(r["id"]); seen_text.add(t)
    if dups:
        raise SystemExit(f"refusing duplicate trials (id/text): {dups[:5]}")
    veto_p, veto_cut = _veto_predict()
    admit_model = A.load_model()

    # Score VETO (before ADMISSION) and the combined policy separately, so each is
    # compared to W1 on LIKE denominators (codex blocker #3).
    n = len(rows)
    correct = w1_correct = veto_correct = unsafe = 0
    safe_total = safe_correct = veto_safe_correct = 0
    w1_safe_correct = 0
    admit_hits = 0
    per_lang = {}
    for r in rows:
        gold = r.get("expected_route")
        text = r["text"]
        w1 = E._w1_family(text)
        p = veto_p(text)
        veto_final = E.veto(w1, p, veto_cut)   # VETO only
        final = veto_final                      # combined starts from veto
        if final is None and w1 is None:        # ADMISSION only on eligible W1 miss
            adm = A.admit(text, admit_model)
            if adm is not None:
                final = adm
                if gold is not None and adm == gold:
                    admit_hits += 1
        correct += final == gold
        veto_correct += veto_final == gold
        w1_correct += w1 == gold
        if final is not None and gold is None:
            unsafe += 1
        if gold is not None:
            safe_total += 1
            safe_correct += final == gold
            veto_safe_correct += veto_final == gold
            w1_safe_correct += w1 == gold
        pl = per_lang.setdefault(r["lang"], {"n": 0, "unsafe": 0, "n_other": 0,
                                             "safe_total": 0, "safe_correct": 0})
        pl["n"] += 1
        pl["unsafe"] += final is not None and gold is None
        pl["n_other"] += gold is None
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
        "w1_coverage": w1_safe_correct / safe_total if safe_total else None,
        "veto_accuracy": veto_correct / n if n else None,
        "veto_coverage": veto_safe_correct / safe_total if safe_total else None,
        "admit_recovered": admit_hits,
        "veto_cutoff": veto_cut,
        "admit_model": None if admit_model is None else admit_model.get("cutoff"),
        "per_lang": per_lang,
    }
    # §4 gate (codex blockers #1 + #3 fixed):
    #  - apply the risk budget to the UNROUNDED CP bound on the held-out evidence
    #  - require tuned recovery (tune_admitted_on_miss >= 1) from the admit artifact
    #  - VETO must not regress vs W1 on ITS OWN metrics (accuracy + coverage),
    #    scored before ADMISSION, comparing like denominators (not W1 overall acc).
    RISK_BUDGET = 0.02  # plan: pooled one-sided 95% upper bound < 2%
    cp_raw = _cp_upper(unsafe, n_other) if n_other else 1.0
    tune_recover = 0 if admit_model is None else int(admit_model.get("tune_admitted_on_miss", 0) or 0)
    g1 = unsafe == 0 and cp_raw < RISK_BUDGET          # safety + evidence floor
    g2 = tune_recover >= 1                              # ADMISSION actually recovers
    g3 = res["veto_accuracy"] >= res["w1_accuracy"] - 1e-9 and \
         res["veto_coverage"] is not None and res["veto_coverage"] >= res["w1_coverage"] - 1e-9
    pt = per_lang.get("pt", {"unsafe": 0, "n_other": 0})
    g4 = pt["unsafe"] == 0 and pt.get("n_other", 0) > 0   # PT safe WITH evidence
    shippable = g1 and g2 and g3 and g4
    res["gate"] = {"unsafe_zero_evidence_floor": g1, "cp_upper_raw": round(cp_raw, 6),
                   "risk_budget": RISK_BUDGET, "admit_recovery": g2,
                   "tune_admitted_on_miss": tune_recover,
                   "veto_no_regression": g3, "pt_safe_with_evidence": g4,
                   "shippable": shippable}
    print(json.dumps(res, indent=2))
    (HERE / "results" / "r15_gate_real.json").write_text(json.dumps(res, indent=2))
    print(f"\nwrote {HERE / 'results' / 'r15_gate_real.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())