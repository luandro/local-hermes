# Real routing corpus (`corpus_real.jsonl`)

**Task:** #bfbc9de7 — freeze an INDEPENDENT, real PT-BR (+EN) routing corpus.
**Built:** 2026-11-28 by `eval/harvest_corpus.py` from the live Hermes transcript.
**Rows:** 45 (13 PT, 32 EN). Source of truth: `~/.hermes/state.db` `messages`
(role=user) — real messages actually sent to the agent, not generated.

## Why this exists
Both seniors rejected the synthetic `r15_cases.jsonl` (89 near-dup rows) as a basis
for the learned R1.5 veto. This corpus is the independent, real-world test set they
asked for. Every row carries provenance (`session_source`, `timestamp`,
`independent: true`) and a `label_reason`.

## How rows were labelled (honest by construction)
- High-confidence only. A row is kept iff:
  - W1 (`plugins/storage-status`) returns a concrete family → that family
    (`label_reason: w1:<family>`), OR
  - W1 returns None AND an action/install/write verb is present → `other`
    (`label_reason: action-override`) — the safety-critical must-fall-through class.
  - Otherwise DROPPED as ambiguous (166 rows) — we prefer fewer, correct rows.
- PT/EN split by a conservative detector.

## CRITICAL caveat — W1 circularity
Because labels come from W1, **W1 scores 100% on this corpus by construction.** Do
NOT report W1 accuracy here as if it were independent. The corpus's real value is:
1. A frozen real-world reference of phrasings the agent actually receives.
2. A **fair, non-circular test for the learned model** (LogReg/R1.5 did NOT make
   these labels).
3. The `corpus_real_review.tsv` file, where a human creates *independent* gold by
   correcting any wrong label (notably the residual-miss rows below).

## First non-circular read (LogReg trained on synthetic, tested here)
- EN: 0.867 · **PT: 0.615** · overall 0.867.
- Dangerous error caught: `Instala o Nginx pelo catálogo...` (gold `other`) →
  predicted `disk` (would wrongly auto-answer an install). Direct evidence of the
  data-starvation both seniors flagged; the synthetic train set lacks PT + these
  real phrasings.

## Residual misses to adjudicate in review
- `Check disk usage on this machine: run df -h / ...` — labelled `other` only due to
  the imperative "run"; arguably a real `disk` query W1 misses.
- The 6 LogReg disagreements listed at harvest time (PT disk/memory/status/docker
  phrasings the learned model confuses with `disk`).

## Reproduce
```
python3 eval/harvest_corpus.py --review   # writes corpus_real.jsonl + review TSV
```
Frozen once a human audits `corpus_real_review.tsv` and the labels are signed off.

## Audit + freeze (2026-11-28)
Reviewed by GLM-5.4 (two independent runs, agreeing) + human pass. Both runs flagged
exactly one wrong label; all other 44 correct.
- **Row `real-c1465838e6`** corrected `other` -> **`disk`** (`label_reason: audit-override`):
  "Check disk usage on this machine: run df -h / ..." is a read-only query; W1 fullmatch
  missed "on this machine" and action-override caught "run". This is the first non-circular
  (independent-gold) row — W1 itself mislabels it.
- Borderline row left as `other` (GLM concurrence): "largest file under ~/models ... Use the
  terminal tool" needs `find`, not a fixed probe.
- Corpus keeps BOTH languages (PT-BR 13 + EN 32) so fine-tuning can target PT-BR while
  retaining EN. Status: **FROZEN** pending final human sign-off.
