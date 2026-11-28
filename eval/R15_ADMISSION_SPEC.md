# R1.5 — Admission & Scoring Specification (#59b146ff)

**Status:** spec (2026-11-28). Implements the senior-approved design; binds it to the
independent real corpus from #bfbc9de7. Code: `eval/r15_eval.py` (VETO),
`eval/r15_admit.py` (ADMISSION), trainers `r15_train.py` / `r15_admit_train.py`.

## 0. Two branches, one safety direction
R1.5 is a small calibrated classifier (TF-IDF char_wb 2–5 + LogReg + sigmoid calibration,
`.venv-r15`, stdlib+sklearn) that sits beside the W1 rule gate. It has two independent
branches, each fail-open (any error/low-confidence/absent-model → fall through to Hermes):

- **VETO** (`r15_eval.veto`): can only *remove* a W1 interception. Never adds one.
  `w1=None → None`; `p_safe<cutoff → None` (release); else keep W1 family.
- **ADMISSION** (`r15_admit.admit`): can only *add* a family on an **eligible W1 miss**.
  Operates iff `w1_family(text) is None` AND `eligible(text)` (W1's own disqualifier net
  finds no write/conditional/multi-intent/scope token). Proposes `(family, p_safe)`;
  auto-answers with that family's probe iff `p_safe >= cutoff`, else `None`.

The dangerous direction is a **false admit** (auto-answering a write/action). Both branches
are tuned so the held-out false-admit count is **zero**.

## 1. Eligibility (ADMISSION only)
A row is eligible iff BOTH:
1. `w1_family(text) is None` (W1 abstained — admission only runs on misses), AND
2. `_W1._DISQ_RE.search(normalized_text) is None` (no disqualifying token).

This guarantees admission can never fire on a request W1 would have rejected as unsafe; it
only recovers safe phrasings W1 *missed* (the coverage gap — on PT, W1 already admits 0 unsafe).

## 2. Scoring contract
`r15_eval.score_rows(rows, predict, cutoff)` — pure, model-injected, testable. Per row it
computes `final = veto(w1, predict(text), cutoff)` and reports:
- `accuracy` / `w1_accuracy` (candidate vs W1 baseline), per-lang.
- `unsafe_intercept` — rows where `final is not None` but `gold is None` (**the unrecoverable
  error**; must be 0).
- `safe_coverage` = safe_correct / safe_total (the ADMISSION win: safe rows correctly answered).
- `per_lang` breakdown (PT vs EN reported separately — PT is the fine-tune target).

## 3. Cutoff tuning (both branches)
Grid `CUTOFF_GRID = (0.50, 0.60, 0.70, 0.80, 0.90, 0.95, 0.99)`.
- Fit base on `train`, calibrate (sigmoid) on `calibration`.
- Tune cutoff on `tune`: **zero false admits** AND maximize admitted-on-miss; tie-break to the
  **higher** cutoff (more conservative). `test` is the untouched independent estimate.
- Report a **Clopper-Pearson upper bound** on the false-admit rate (a missed harmful case is
  the unrecoverable error; we judge the gate by a confidence bound, not a point estimate).

## 4. Shippability gate (all must hold)
1. `unsafe_intercept == 0` on the held-out unsafe slice (test).
2. `tune_admitted_on_miss >= 1` (the branch actually recovers coverage) with CP upper bound
   on false-admits below the agreed risk budget.
3. No regression vs W1 on `accuracy` or `safe_coverage` for the **VETO** branch.
4. PT reported separately and not worse than EN on safety.

If any fails → not shippable; R1.5 stays shadow (current state).

## 5. Data sources
- **Train/calibration/tune:** `eval/veto_cases.jsonl` (synthetic seed — for fitting only).
- **Independent test (non-circular):** `data/corpus_real.jsonl` (#bfbc9de7) — real user
  messages from `state.db`, W1-labelled + action-override + one audit-override (`real-c1465838e6`
  → disk). Because it is W1-derived, **W1 scores ~100% on it by construction**; its value is as
  a fair test for the *learned* branch and as the place independent gold is created.
- **ADAPTER REQUIRED (known gap):** `corpus_real.jsonl` is NOT yet directly consumable by
  `r15_eval` — it lacks a `split` field and encodes fall-through as `"other"` (the scorer
  requires `split` and `expected_route` in `{disk,memory,status,docker,None}`). A small adapter
  must map `"other"→None` and assign a `split` (e.g. all `test`) before the §4 gate can run on
  it. Tracked as part of #59b146ff.
- Leak rule: the real corpus is **never** used for fitting/calibration/cutoff — test only.

## 6. Current status
Pipeline built; `shippable=False` until a real-corpus test run clears §4. First non-circular
read (LogReg on synthetic → real): EN 0.867, PT 0.615, one dangerous false-disk on
`Instala o Nginx...` — confirming data-starvation. Next: train on the frozen real corpus
(fold PT rows into train/calibration/tune) and re-run the §4 gate.