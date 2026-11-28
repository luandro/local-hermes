# Corpus loop — ongoing real-traffic harvest + label (R1.5 data engine)

**Task:** follow-on to #bfbc9de7. **Plan:** `research/senior-plan-harvest-loop-2026-11-28.md`
(codex gpt-6.2-sol). **Code:** `eval/corpus_loop.py` · **Tests:** `eval/test_corpus_loop.py`.

## Why
R1.5 (learned router) is data-starved — the §4 gate on the 45-row real corpus shows 0 unsafe
intercepts but 0 coverage. The bottleneck is **volume of real labelled traffic**. This loop
grows the corpus automatically from real Hermes usage, cheaply (W1 rules only, no model load),
with a human approval gate.

## Safety invariant (the whole point)
The **automatic path has no write target for the frozen corpus and no authority to promote a
label.** W1 only *proposes*; a row becomes usable **only after explicit human approval**. This
makes an automatic false-safe promotion (auto-answering a must-fall-through request — the
unrecoverable error) structurally impossible. `export` refuses to overwrite
`data/corpus_real.jsonl` and writes only new versioned files via atomic rename.

## State: a private SQLite ledger (never in git)
Default `~/.local/share/hermes-corpus/ledger.db` (override `HERMES_CORPUS_LEDGER`). Holds the
high-water cursor, candidate queue, approvals, and the dedup index (norm + redaction hashes).
The live transcript (`~/.hermes/state.db`) is opened **read-only** (`mode=ro`), paged by
monotonic message `id` up to a pinned ceiling; each page commits atomically (candidates +
cursor together), so an interrupted run resumes without skipping or duplicating.

## Subcommands
```
python3 eval/corpus_loop.py rebootstrap --reset-cursor   # seed dedup from frozen 45; reset cursor
python3 eval/corpus_loop.py harvest [--max-pages N] [--page-size N]   # incremental scan
python3 eval/corpus_loop.py stats                        # growth + backlog (ledger only)
python3 eval/corpus_loop.py approve <id> <route> --reviewer WHO [--rationale ...]
python3 eval/corpus_loop.py reject  <id> --reviewer WHO
python3 eval/corpus_loop.py export --out data/corpus_v2.jsonl   # atomic, APPROVED rows only
```
`<route>` ∈ `disk|memory|status|docker|other`. Export maps `other → null` for the scorer.

## Human review workflow
1. `harvest` queues candidates. `stats` shows `pending_by_proposal` (null = ambiguous, needs a
   human label; `other`/family = W1's proposal, still needs confirmation — W1 is not gold).
2. Review the backlog (sanitized, redacted text in the ledger). Approve/reject each by id.
   A safe (`disk|memory|status|docker`) label asserts the **whole** request is a single
   read-only probe with no extra action; anything else → `other`.
3. `export` approved rows to a new versioned file; keep the frozen 45 as a regression benchmark.

## Scheduling (human decision — NOT auto-enabled)
`deploy/hermes-corpus-harvest.{service,timer}` — a daily oneshot, `Nice=19`, idle I/O,
`TimeoutStartSec=300` (no detached watcher). Enable only after a manual run confirms
runtime/RAM/cursor on this box:
```
systemctl --user daemon-reload
systemctl --user enable --now hermes-corpus-harvest.timer
```

## Tests
`python3 -m unittest discover -s eval -p 'test_corpus_loop.py'` — 7 tests, stdlib only, temp
state.db + ledger (never touches real ones): id gaps + skewed timestamps, live inserts beyond
ceiling, norm/redaction/frozen dedup, ambiguous→pending (not auto-labelled), approve requires
pending + valid route + no double-approve, export refuses frozen + `other→None` + atomic,
rebootstrap dedup.

## Status / next
Built + tested; real state.db dry-run queued 186 candidates (read-only, cursor paged). Pending:
human review of the backlog, then `export` → re-run §4 gate on the grown corpus. Timer left
for human to enable.