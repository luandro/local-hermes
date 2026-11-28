# Real-traffic harvest and label loop — implementation plan

**Recommendation.** Extend the one-shot harvester with a bounded incremental command and run it daily from a systemd user timer. Keep the review queue and approved labels in a private SQLite ledger. Hold the existing 45-row corpus fixed as a regression benchmark. Promote new rows through independent review before using them for training or evaluation.

The checked-in gate report records **0 unsafe intercepts across 38 must-fall-through rows, 0 of 7 safe rows covered, and a 7.58% one-sided upper bound on the unsafe-interception rate**. The growth target needs to track independently reviewed examples in each class, especially safe W1 misses and must-fall-through cases. [Gate report](/home/luandro/Dev/AI/local-hermes/eval/results/r15_gate_real.json)

## 1. Run one bounded harvest per day

Make the command runnable manually from day one. Once verified, schedule the same command through a systemd user timer with catch-up after missed runs and a bounded service runtime. Start with a few hundred source rows per page and a small per-run time budget. Use low CPU and I/O priority. A manually invoked one-shot requires someone to remember to run it. An in-process Hermes hook puts capture and failure handling on the request path.

The daily job opens the transcript with `mode=ro`, reads a page, closes the read transaction, then filters, redacts, and calls only `classify_intent`. Model loading, probes, audit, training, and gate runs stay out of the timer. Before a human enables the timer, measure elapsed time and peak memory on the ThinkPad and verify that the source read uses an indexed ID range. [Current harvester](/home/luandro/Dev/AI/local-hermes/eval/harvest_corpus.py:93) · [W1 classifier](/home/luandro/Dev/AI/local-hermes/plugins/storage-status/__init__.py:248)

## 2. Checkpoint the scan and protect frozen data

- **Verify the cursor contract first.** Confirm against the installed writer and schema that new messages get monotonically increasing integer IDs and establish whether message content can be finalized after insertion. Pin a committed maximum ID at the start of a run and page by ID up to that maximum. Advance through every scanned ID, including non-user and discarded rows. Timestamps are provenance only, so clock skew and equal timestamps cannot skip rows. Bootstrap from the start in bounded pages to recover the previously dropped ambiguous rows.
- **Commit each page atomically.** Store candidate inserts, deferred IDs, drop counters, and the last scanned ID in one transaction in the separate ledger. An interrupted run replays the last uncommitted page. Use a shared nonblocking process lock for manual and timer runs. On a busy or locked source, use a short timeout and retry on the next run. On incompatible schema, DB replacement, or a maximum ID below the cursor, stop and require a reviewed rebootstrap that preserves the ledger. Track detectable DB identity and schema changes. A same-file rewrite can evade these checks, so monotonic IDs and append-only behavior are prerequisites for a lossless cursor.
- **Handle incomplete records explicitly.** Uncommitted rows are outside the read snapshot. Handle committed null or incomplete user rows according to the writer contract. If they can be finalized later, persist their IDs in a bounded retry queue before advancing the cursor. If the writer supports later edits to already-valid rows, establish a reliable change cursor before claiming lossless capture. Use a left join if session metadata is needed so missing metadata cannot silently drop a message.
- **Deduplicate across the entire lifecycle.** Seed the ledger with frozen IDs and normalized redacted text. Compute the legacy `real-` ID from normalized original text before redaction, as the current harvester does. Also deduplicate on normalized redacted text and keep a full local fingerprint for new candidates. Quarantine distinguishable legacy-prefix collisions and redaction collisions where the samples could differ in meaning. Pending, rejected, approved, and frozen entries all participate in deduplication. Require explicit output paths for the legacy writer and reject paths targeting frozen data. Publish reviewed batches as new versioned files through temporary-file writes and atomic rename. [Legacy ID and output behavior](/home/luandro/Dev/AI/local-hermes/eval/harvest_corpus.py:148)

## 3. Queue proposals and apply the safety rule at approval

Use W1 and the action rule to propose `disk`, `memory`, `status`, `docker`, or `other`. Queue eligible ambiguous rows with no proposed label. Queue the confident proposals too, so W1 cannot become its own gold-label authority. Preserve useful multi-intent requests when privacy screening and scope allow, since they can be strong fall-through examples. Keep harness blobs and unusable material out. Store sanitized text, a stable ID, rule version, and minimal provenance in the private ledger. Report redaction failures and review backlog without logging transcript text.

Review in batches independent of capture. An optional LLM can propose a label using only approved, sanitized review material. Have the reviewer judge the full request before seeing W1’s suggestion. Import decisions keyed to candidate ID and reviewed text digest, with the approved route, rationale, and reviewer provenance. Keep decisions in the ledger and support a batch exchange file. Reserve `_OVERRIDES` for the historical seed. If an approved label later proves wrong, record a superseding decision and exclude or correct the row in the next dataset version while preserving the old artifact.

**Safety invariant.** The automatic path has no write target for the frozen corpus and no authority to promote a label. A safe label requires explicit human confirmation that the entire request is a single supported read-only probe with the intended target and no extra action. Confirmed must-fall-through requests get `other`. Missing context, disagreement, or meaning changed by redaction leaves the row pending or excluded. This prevents automatic false-safe promotion. Human labeling can still be wrong, so require a second independent review for held-out safe labels. Home-path replacement alone is insufficient for publication. Keep text and review files private by default, screen for credentials and sensitive identifiers, and require human approval for exports or external LLM use. [Current label and redaction rules](/home/luandro/Dev/AI/local-hermes/eval/harvest_corpus.py:78)

## 4. Measure usable growth and rerun §4 at milestones

Add a ledger-only `stats` command. Show scan lag, new unique candidates, drops by reason, pending backlog and age, approvals per week, and approved counts by language, route, split, and W1 hit or miss. Track independent request families alongside raw row count. Assign paraphrases and translations to the same split across training, calibration, threshold tuning, and held-out testing. Keep the existing 45 cases and their families out of fitting. Maintain a prospectively sampled, independently reviewed holdout so audit prioritization does not define the evaluation distribution.

Run §4 manually when there is both a frozen candidate model and a meaningful increment of reviewed held-out data. Pin corpus and model digests and both branch cutoffs. Report unsafe intercepts with denominators and bounds, exact-route coverage, W1 comparison, and correct admissions on W1 misses by language. The current `shippable` calculation does not enforce an evidence floor or require recovered coverage. Add those explicit acceptance criteria before using its result for a ship decision. As one candidate evidence floor, zero events in 149 independent must-fall-through cases yields a pooled one-sided 95% upper bound below 2%. A language-specific claim needs its own evidence. [Adapter](/home/luandro/Dev/AI/local-hermes/eval/corpus_adapter.py:30) · [Gate decision](/home/luandro/Dev/AI/local-hermes/eval/r15_gate.py:110)

## 5. Keep the patch and verification small

**Files.** Change `eval/harvest_corpus.py` to share filtering and proposal logic and expose the incremental, review, and stats commands. Add one stdlib `unittest` module under `eval/`, a systemd user service and timer template, and a short README section. Add explicit dataset and output arguments to `eval/corpus_adapter.py` and `eval/r15_gate.py` when wiring the first reviewed snapshot. Keep the ledger, review batches, and growing corpus outside the checkout.

**Tests.** Use `sqlite3`, `tempfile`, and `unittest` fixtures for monotonic scans with ID gaps and skewed timestamps, live inserts beyond the run ceiling, locks, schema drift, replaced sources, and deferred incomplete rows. Inject failure before and after page commit and during export. Assert no skipped or duplicated rows and byte-identical frozen fixtures. Cover replayed and stale audit decisions, legacy IDs and redaction collisions, malformed labels, mixed-intent requests, ambiguous proposals, sensitive text, and an audit that tries to promote an unsafe row automatically. Verify family-disjoint splits and `other` mapping to scorer `None`. Then do one bounded manual run on the ThinkPad and check runtime, peak memory, cursor progress, and output locations before enabling the timer.

**Human decisions.** Approve timer activation and cadence, retention and any external review or publication, the safe-label review policy, and the minimum safety and coverage evidence required for shipment. This plan used repository code and the checked-in result. The live database, installed writer contract, query plan, and resource usage remain unverified.


Resume in Codex: codex resume 01a22469-0b88-7ec0-8550-f95e1ca19a3f

## REVIEW (codex gpt-6.2-sol, 2026-11-28) — NO-SHIP until 2 blockers fixed
Codex adversarially traced harvest->export->rebootstrap. Found 2 approval-bypass BLOCKERS
(both fixed in d1fab6b follow-up; 9 tests now, full suite 49 pass):
1. **Rebootstrap seeded frozen rows as status='approved'** -> they were exportable without the
   human gate, even though frozen rows are W1-circular (not independent gold). FIX: seed as a
   distinct status='frozen' (dedup-only, NEVER exportable). Verified: approved_total=0 after
   rebootstrap; export refuses with no approved rows.
2. **Export marked rows exported by status, not by written ids** -> a row approved AFTER the
   SELECT snapshot would be marked 'exported' without being in the file. FIX: mark only the
   exact ids written (WHERE id IN (...)). Regression test added.
Note: codex review process hung after capturing findings (~25min, log static); findings were
recovered from the captured message + log and verified against the code before fixing.
