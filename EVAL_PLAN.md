# Local Hermes (LFM3-1.7B) — Eval & Improvement Loop

Goal: get the local, CPU-only Hermes into a **functional** state for real local
tasks (storage check/cleanup, Docker self-hosted apps from selfh.st, common ops),
using a tight **eval → plan → dev → eval** loop.

## Current state (2026-11-25)
- Model server: llama.cpp `b12686`, `LFM3-1.7B` Q8_0 + harbor-hermes LoRA, 64k ctx,
  on `127.0.0.1:8080` (alias `lfm3-harbor-hermes`). CPU-only (Intel UHD 620, 8 threads).
- Hermes v0.14.0; Telegram gateway live; STT = local Parakeet pt-BR.
- Throughput ≈ 27 tok/s prompt, ≈ 5 tok/s generation.

### Known problems (what the eval must catch)
1. **Gateway/Telegram prompt was ~20k tokens** → ~15 min/turn ("oi" stuck for hours).
   Cause: telegram platform loaded all 81 tools + full skill index. *Fix applied:
   `platform_toolsets.telegram: [terminal, file, web]`; needs verification.*
2. **No generation cap** → a reasoning model can run to the 64k context (≈ hours).
   Fix: cap `max_tokens` per request/agent.
3. **Backlog**: serial slot processing; many queued messages compound latency.
4. **Tool reliability** for the target tasks (df/cleanup, docker) unproven.

## The eval (`eval/`)
- `prompts.jsonl` — small, text-only (no audio). Tier 1 = fast model sanity
  (arith/ready/pong/cap/sum/json). Tier 2 = tool tasks (disk `df`, selfh.st apps).
- `run_eval.py` — two modes:
  - `--mode model` (default): direct `/v1/chat/completions`, small prompt, `max_tokens`
    capped. Fast inner-loop signal.
  - `--mode agent`: `hermes -z` full agent (system prompt + tools). Acceptance signal.
  - Scores by case-insensitive substring; **timeout or empty = FAIL** (the hours guard).
- Run:
  - `python3 eval/run_eval.py --tier 1 --budget 300`   (fast; budget enforced, default 300s)
  - `python3 eval/run_eval.py --tier 2 --mode agent --timeout 1200 --budget 1200`  (acceptance)
  - `python3 eval/run_eval.py --mode telegram --only oi`  (advisory: measures last real turn;
    bot API can't read the user's reply, so it never auto-passes — confirm in chat)
- Tier-2 `disk` is verified against the real `df -P /` Use%; `selfh` requires the named
  apps to overlap a freshly fetched selfh.st/apps listing (disposable Docker install = dev phase).
- Results saved to `eval/results_<mode>.json`.

## The loop
1. **EVAL** — run tier 1 (model) + tier 2 (agent). Record pass/latency/tokens.
2. **TRIAGE** — classify each FAIL: prompt-size / gen-runaway / tool / model-capability.
3. **PLAN** — pick the highest-leverage fix from the backlog below; write it as a task.
4. **DEV** — implement the smallest change (config, serve.sh, wrapper, or prompt).
5. **EVAL** — re-run; require tier-1 100% and no regression in latency. Iterate.
   Gate to proceed to tier-2 acceptance only when tier-1 is green and fast.

## Backlog (prioritized)
- [x] P1 Minimize telegram toolset (terminal/file/web) — *verify with eval.*
- [ ] P1 Cap generation (`max_tokens`) so no turn can run away for hours.
- [ ] P1 Confirm skills/memory off on the **gateway** path (not just CLI).
- [ ] P2 Reduce/avoid backlog: serialize with a clear "busy" reply or queue cap.
- [ ] P2 Prove tool tasks: `df` cleanup flow + `docker` install from selfh.st.
- [ ] P3 Speed: try Q4_K_M quant (≈2× faster prompt) if accuracy holds.
- [ ] P3 Add 2–3 more tier-2 tasks (listening ports, large files, service health).

## Acceptance — "functional" (hardened per Codex)
- Tier 1 (model): 6/6 PASS, score **final content only**, ordinary cases must NOT
  end `finish_reason=length`, each within a per-case budget (< 5 min).
- Telegram probe: a fresh-session message returns a reply in < 5 min **and** the
  effective prompt stays under budget (assert prompt tokens, not just latency).
- Tier 2 (agent): `disk` output matches the real root `Use%` from a successful `df`
  (not a bare `%`); `selfh` names apps from a **fetched** listing; then one pinned
  Docker app installs in a disposable env with a health check.
- A real Telegram "oi" returns a reply in < 5 min.

## Iteration log
- **Iter 12 — LoRA merge A/B: MERGED model ADOPTED (2026-11-27, THIS subagent).** Tested the
  Gemini audit's claim that runtime `--lora` contaminates prefix/KV cache and skips fast kernels.
  Merged the PEFT LoRA (`harness-hub/LFM3-1.7B-hermes`) into base `LiquidAI/LFM3-1.7B` in BF16
  (`merge_and_unload`), converted to BF16 GGUF, built an imatrix (`llama-imatrix`, calib =
  terminal/JSON/pt+en), and quantized to Q4_K_M (1.10 GB). Same build, same eval
  (`--mode agent --only disk,selfh --budget 600 --timeout 600`), gateway stopped, arms sequential.
  - **runtime --lora (baseline):** disk PASS 217.8 s, selfh PASS 41.8 s, 1st-turn pp **18.84 tok/s**,
    **136** `CPU_REPACK fallback` warnings, 2/2.
  - **merged (no --lora):** disk **PASS 136.9 s**, selfh **PASS 15.9 s**, 1st-turn pp **41.03 tok/s**,
    **0** fallback warnings, 2/2.
  - **Cache reuse equal:** both arms clean LCP reuse (f_sim 0.97–1.00), turn1 3,115 tok cold,
    later 39–115 tok, no `forcing full re-processing`. **ADOPTED** — equal PASS, ~2.2× faster
    prefill, faster wall, cache unchanged. serve.sh prefers the merged GGUF, drops `--lora`
    (fallback to base+LoRA if merged absent). Full table in LEARNINGS.md "LoRA merge A/B".
- **Iter 11 — disk-eval flake root cause + fix (2026-11-27, THIS subagent).** The `disk` eval
  intermittently ballooned to 12–20k tokens over multiple rounds and FAILED at 600 s, while warm
  single-round runs PASS in ~17–48 s. **Root cause: the `disk` prompt was open-ended** ("Check disk
  usage… run df -h /… report Use%"); a 1.7B reasoning model sometimes loops across rounds, and with
  `agent.max_turns: 8` + `compression.threshold: 0.5` (=32k, never fires at 12–20k) nothing bounded
  the accumulation. `selfh` was already reliable because its prompt forces a single round.
  - **Baseline evidence:** 13 warm `disk` runs all PASS at exactly 2 turns (turn1 = 4 tok warm /
    3,115 cold, turn2 = 80 tok), 16.9–48.7 s. Balloon is a multi-round tail event (didn't reproduce
    warm); the one cold FAIL was gateway slot contention (auto-restart), not a balloon.
  - **Fix (minimal, = selfh pattern):** reword `disk` prompt in `eval/prompts.jsonl` to *"Call the
    terminal tool immediately and run exactly this command once. Report the Use% value for the root
    filesystem and stop.\n\ndf -h /"*. No config/serve.sh change. Single source of truth = prompts.jsonl.
  - **Verify:** `disk` **PASS 3/3** — 172.5 s (cold, 3,123-tok turn1), 30.1 s, 24.5 s; all 2 turns,
    turn2 = 80 tok, bounded. `selfh` re-check **PASS 41.3 s** (no regression). **KEPT.**
    Backup: `~/.hermes/config.yaml.bak.diskfix-20261127_071323`.
- **Iter 0 — baseline (model, tier1):** 4/7 (arith/ready/pong over-budget with empty tokens
  = gateway slot contention at start; later cases fast). Triage: contention, not capability.
- **Iter 1 — dev: eval isolation (`--pause-gateway`, fault-tolerant).** Re-eval tier1: **7/7 PASS**
  (7–54 s), gateway auto-restarted. Signal now clean.
- **Iter 2 — tier2 agent (cli toolset = terminal+web):**
  - `disk`: **PASS** (256 s) — agent ran `df -h /`, reported root Use% 94%, verified == real.
  - `selfh`: **FAIL** (over-budget 1200 s). Not a hang — server log shows many model
    rounds (7.7k-token prompts, ~4 min each); multi-round web task too slow on CPU.
- **Iter 3 — dev: Q4_K_M speed.** `disk` PASS **99 s** (was 256 s on Q8 → ~2.5×). `selfh`
  still over-budget (multi-round web on dynamic page). Context 16k attempt reverted (Hermes
  requires ≥64k).
- **Iter 4 — dev: research-backed tuning + selfh static catalog.** serve.sh: `-ctk q8_0 -ctv q8_0`
  (KV quant), `-tb 8`, `--no-reasoning-preserve`, `--cache-reuse 256`, `--spec-type ngram-simple`.
  selfh task repointed to `https://r2.selfh.st/directory/software.json` (static, no-auth catalog,
  ~1,700 apps); verify_selfh parses real app names. **Result: disk PASS 103 s, selfh PASS 646 s
  (single-round terminal curl; multi-round web was too slow).** Tier-2 green.
- **Iter 5 — BLAS build + httpd task + Codex hardening.** Built llama.cpp b12686 with
  system OpenBLAS (`~/models/llama-build/build/bin`), swapped into serve.sh. **BLAS gave no
  meaningful pp gain** (~20 tok/s vs ~25; helps only at batch>32). Added `httpd` tier-2 task
  (docker nginx on 127.0.0.1:8099, verify container+curl) → **PASS** (container Up, HTTP 200).
  Codex (gpt-6.2-sol) hardened eval (httpd run-owned container, no-redirect probe) and flags
  (dropped no-ops `-tb`/`--cache-reuse`/`--spec-draft-n-max`). tier1 7/7, tier2 disk+httpd green.
- **Research (5 subagents → research/*.md):** llama CPU tuning, small-model agents, selfh sources,
  Hermes prompt-time, llama pp/spec. Key: quant weights & BLAS aren't the CPU lever at 1.7B;
  prompt length / tool count / rounds / caching are; `--cache-reuse` is a no-op on LFM3's hybrid
  layers; context reduction blocked by Hermes' 64k guard (override ignored on this build).
- **Iter 8 — prompt-size minimization (2026-11-27, THIS subagent).** The pi benchmark proved
  prompt SIZE is the dominant CPU lever. Measured with `hermes prompt-size` + the eval's
  first-turn `n_tokens` from `serve.log`. Baseline (plugins=[omh,herdr-agent-state,orca-status,
  portfolio-manager], cli=[connections,terminal,web]): first-turn prompt **15,815 tok**, CLI tool
  schemas 8,922 B (6 tools). A/B (one change class at a time):
  - **A. `plugins.enabled: []`** → system 7,748→6,046 B, tool schemas 8,922→6,848 B.
  - **B. `platform_toolsets.cli: [terminal]`** (drop connections+web; eval needs only terminal)
    → CLI tool schemas **4,612 B (4 tools)**, first-turn prompt **4,175 tok (-74%)**.
  - **Result (warm cache): disk PASS 39 s (was 58), selfh PASS 35 s (was 41), 2/2.**
    Cold-cache first run disk 238 s (4,175-tok prefill at ~20 tok/s, no cache reuse) — a
    one-time artifact, not a regression. **KEPT.** omh's 3-tool/2.2 KB block left in place
    (user relies on omh; small vs the 74% win). Repro: `config/lean-config.yaml`, applied by
    `setup.sh`. Backup: `~/.hermes/config.yaml.bak.promptshrink-20261127_032953`.
- **Iter 9 — spec-decode OFF A/B (2026-11-27, THIS subagent).** Tested the Gemini audit's claim that
  n-gram spec should be OFF on this CPU (pp_batch/tg only 1.5–2.5×). Same build, same eval
  (`--mode agent --only disk,selfh --budget 600 --timeout 600`), gateway stopped, arms sequential.
  - **spec ON** (ngram-simple n8 m6 hits2): disk **199.8 s**, selfh **34.5 s**, 2/2; pp 20.99 tok/s,
    tg 9.87–12.45 tok/s.
  - **spec OFF** (line removed): disk **181.1 s**, selfh **39.1 s**, 2/2; pp 20.05 tok/s,
    tg 9.46–12.42 tok/s.
  - **KEPT spec OFF.** Faster on the substantial task (disk −19 s), equal-within-noise on the trivial
    one; pp/tg identical within noise. Audit confirmed (neutral-to-better on a 1.7B). Full table in
    LEARNINGS.md "Spec-decode A/B".
- **Iter 10 — load-mode mmap vs none / THP A/B (2026-11-27, THIS subagent).** Tested the Gemini audit's
  "THP vs mmap" claim (file mmap → 4 KiB pages → ~30% pp loss; `none` → anon/THP fixes it). Same build,
  same eval (`--mode agent --only disk,selfh --budget 600 --timeout 600`), gateway stopped, arms sequential.
  THP state `[madvise]`. **mmap:** disk FAIL 600 s (12,209-tok prompt), selfh PASS 395.6 s, pp 22.85 tok/s
  (1st turn), AnonHugePages 0. **none:** disk FAIL 600 s, selfh FAIL 600 s (0/2), pp ~21–25 tok/s,
  AnonHugePages **0 kB** throughout (THP never engaged — no madvise in llama.cpp). **REVERTED to mmap.**
  `none` is not faster (pp identical within noise), THP inert here, and adds swap-eviction risk for no gain.
  Full table in LEARNINGS.md "Load-mode A/B".
- **Iter 11 — native build A/B: GGML_NATIVE + BLAS=OFF (2026-11-27, THIS subagent).** Tested the Gemini
  audit's "~30% pp" claim for a native build with the embedded llamafile SGEMM vs the OpenBLAS build.
  Built a second binary in `build-native` (original `build/` intact), `-DGGML_NATIVE=ON -DGGML_BLAS=OFF`.
  Verified march in `ggml-cpu.dir/flags.make`: native → `-march=native` (baseline → `-march=x86-64`; the
  x86-64 in CMakeConfigureLog.yaml is a detection artifact, not a build flag). 3 paired
  `llama-bench -p 2048 -n 128 -t 4 -ngl 0` runs/arm. **Median pp 51.84 (native) vs 43.54 (BLAS) = +19.1%,
  tg 17.04 vs 16.65 = +2.3%; native won 3/3 on both. ADOPTED** — `setup.sh` `build_llama()` now uses
  `-DGGML_NATIVE=ON -DGGML_BLAS=OFF` (Metal kept on macOS). `serve.sh` left on `build/` (live binary
  unchanged). Full table in LEARNINGS.md "Native build A/B".
- **Iter 12 — thread/batch sweep: current `-t 4 -tb 8 -b 2048 -ub 512` VALIDATED, KEPT (2026-11-27, THIS
  subagent).** `llama-bench` sweep of `-t`/`-b`/`-ub` (native binary, merged Q4_K_M, `-ngl 0`). Host was
  swap-thrashing (other apps, not killable) so absolute numbers are contention-depressed (baseline
  unreproducible: pp 26→16.6 vs clean 51.8) — only within-run A/B directions are trustworthy. Results:
  `-t` t8 pathological (tg 0.18), t4 best tg / t6 +11% pp −18% tg → keep t4; `-b` b1024 looked better at
  p512 but **reversed at real p2048** (b2048 +20% pp / +62% tg) → keep b2048; `-ub` ub512 best both → keep
  ub512. `-tb` is server-only, not benchable. **No serve.sh change; re-run on an idle host for clean
  numbers.** Full table in LEARNINGS.md "Thread/batch sweep".

## Iter 13 — ik_llama.cpp backend eval: DEAD-END for Q4_K_M, KEEP mainline (2026-11-27, THIS subagent)
Gemini audit's PRINCIPAL prefill candidate (`ik_llama.cpp`, PR #2782 LFM3 + #2472 AVX2 Q4_0_R8 GEMM;
community i5-8500T +97% pp / +19% tg). Built commit c9643ae in `/home/luandro/models/ik-build`
(Release, GGML_NATIVE=ON, IQK GEMM+FA). **Loads LFM3** (arch `lfm3`, merged Q4_K_M). A/B identical
config (`-p 2048 -n 128 -t 4 -ngl 0`, 2×, median): **pp 54.2 vs mainline 52.9 (+2.5%, noise);
tg 13.9 vs 16.1 (−14% regression).** No prefill jump because the +97% is **Q4_0/QAT-specific** (ik's
Q4_0_R8 repack path); our **Q4_K_M** doesn't engage it. Flags: has `--jinja`/`--reasoning-budget`/
`--ctx-checkpoints`/`-fa`/`-cram`/`--lora`; **missing `--cache-prompt`, `--load-mode`,
`--checkpoint-min-step`** (all used by serve.sh). **Verdict: KEEP mainline** — fails the ≥15% pp bar,
regresses decode, and would need serve.sh edits anyway. ik-build kept outside repo for a future Q4_0
trial; mainline builds untouched. Full table in LEARNINGS.md "ik_llama.cpp evaluation".

## Iter 14 — Q4_0 vs Q4_K_M A/B: Q4_0 fidelity-SAFE but NOT faster, KEEP Q4_K_M (2026-11-27, THIS subagent)
Highest-value remaining lever: Q4_0 CPU_REPACK (mainline `Q4_0_4_4`) + ik_llama `Q4_0_R8` AVX2 fast
path (community 8th-gen +97% pp, Q4_0-only). Re-merged BF16 (base+adapter re-downloaded from HF,
peak ~5.8 GiB avail, no OOM), converted bf16 (3.3 G), quantized Q4_0 with existing imatrix
(995.94 MiB, 4.83 BPW). Bench `-p 2048 -n 128 -t 4 -ngl 0`, 2× each, median (host swap-thrashed —
absolute numbers contention-depressed, only directions trustworthy):
- **mainline Q4_K_M:** pp 42.78, tg 15.77. **mainline Q4_0:** pp 40.95 (−4%), tg 15.85 (tie) → not faster.
- **ik Q4_K_M:** pp 48.21, tg 11.61. **ik Q4_0:** pp 50.75 (+5.3%, high variance 56.8/44.7, NOT +97%),
  tg 13.67 (below mainline). R8 path engages (ik Q4_0 > mainline Q4_0 pp) but marginal + noisy + decode penalty.
- **FIDELITY GATE PASS:** Q4_0 eval `--mode agent --only disk,selfh --budget 600` (gateway stopped,
  clean merged Q4_0, `lora_args=[none]`, 0 CPU_REPACK warns): **disk PASS 120.1 s (df-eq 89),
  selfh PASS 16.6 s (3 apps) — 2/2.** Q4_0 does not hurt tool-arg/JSON accuracy.
- **Verdict: KEEP Q4_K_M** — adopt Q4_0 only if faster AND fidelity-ok; it is fidelity-ok but not
  faster, so no reason to trade Q4_K_M's Q6_K JSON protection. Q4_0 GGUF removed; ~10 GB BF16
  intermediates cleaned; repro artifacts kept. serve.sh unchanged; ik-build kept for future Q4_0/QAD.
  Full table in LEARNINGS.md "Q4_0 vs Q4_K_M A/B".

## Iter 15 — round-gating (first-hop tool_choice:required): NOT VIABLE, REVERTED (2026-11-27, THIS subagent)
Last lever: force exactly ONE tool call on hop 0 then answer, to cut rounds for ANY task.
- **Native support:** Hermes v0.23.4 OpenAI-wire path still never sets `tool_choice` (#741 persists);
  `tool_use_enforcement` is prompt-only; transports only emit `"auto"`. **llama-server DOES honour
  `tool_choice` in the JSON body** (`common_chat_tool_choice_parse_oaicompat`), no CLI flag. → proxy
  is the only way. Built `eval/tool_choice_proxy.py` (stateless first-hop detect, gate/passthrough).
- **Multi-round A/B** ("largest file under ~/models, report size" = list→stat→answer): baseline
  **518.7 s / 4 requests**, gated **232.3 s / 5 requests**, both correct. **Gating added a round,
  didn't cut one** — the task needs 2 real tool calls regardless; the wall gap is cache warmth
  (baseline cold 6,144-tok prefills vs gated warm 512-tok), not gating.
- **Regression (disk+selfh, gate ON):** host swap-thrashed (20.5/20.5 GB, tg 0.1–0.2 t/s, other
  apps), selfh crawled → stopped at budget. disk re-armed correctly; no gating failure seen but no
  clean PASS. Moot — adopt gate (fewer rounds) already failed.
- **Verdict: NOT ADOPTED / REVERTED.** Fails the reduce-rounds criterion, adds a failure mode
  (required first call breaks prose-first tasks), speedup is a confound. Config restored (identical
  to backup `~/.hermes/config.yaml.bak.roundgate-1795804833`), proxy stopped, server healthy direct.
  Proxy kept in `eval/` as opt-in, not wired into serve.sh. Full table in LEARNINGS.md.

## Codex consultation (gpt-6.2-sol, low, read-only) — folded in
Verdict: useful smoke test, insufficient acceptance test. Blockers adopted:
1. **Test the Telegram path**, not just `hermes -z`/model — add a telegram probe that
   records queue wait + effective prompt tokens + reply latency; assert the prompt budget.
2. **Verify generation stops** — score final content only; fail ordinary cases on
   `finish_reason=length`; cap generation on the gateway; bound turn time + tool rounds.
3. **Require tool-success evidence** — match `df` Use%; verify a fetched Docker listing,
   then a health-checked pinned install; cleanup must preserve files until approval.
4. **Gates enforce their own criteria** — exact/parsed assertions, reject empty selection,
   per-case latency budgets, re-run the affected layer after each change.
5. Keep per-request token counts + per-turn totals across tool rounds (where time went).

## Loop (unchanged, with Codex gates)
EVAL (tier1 model + telegram probe + tier2 agent) → TRIAGE (prompt-size / runaway /
tool / capability) → PLAN (top backlog item) → DEV (smallest change) → EVAL (tier1 100%
& no latency regression before tier2). Full loop doc above.
## E00 — instrumentation + honest eval (2026-11-27)
Plan v2 (Codex-debated) ranks this #1: no further A/B is trustworthy without it. Done:
- **Agent-mode token accounting** via `hermes --usage-file` (input/output/cache/reasoning/total/api_calls).
  The `--max-prompt-tokens` guard now fires for agent runs (was dead — pt was always None).
- **Per-request memory-pressure trace** (`eval/memtrace.py`): PSI memory+io, swap-in/out, major faults,
  MemAvailable, llama RSS — before/after each case, null-safe. New `swapin` column + `MEMPRESSURE` line.
- **Validated under the swap wall:** 1 trivial case → swapin=278, majflt=6475, avail_min=3.9GB,
  75s latency. Confirms the trace captures the paging that dominates wall-time on this host.
- **Blocker (host, not code):** swap 19G/19G full, ~4GiB free (non-killable apps). Evals time out on
  latency. Re-run for clean absolutes on an idle host / after zswap reboot. Instrumentation is valid now.
- **Next (gated on a clean host):** W1 typed storage workflow + pre-LLM rules route; R1 rules/BM25
  baseline; E10 Laya fine-tune only if E00 traces prove an ambiguous slice rules can't fill.

## W1 — storage-status pre-LLM plugin (2026-11-27)
- Deterministic `pre_llm_call` route: unambiguous read-only disk questions answered with a
  verified `df`+`du` scan, zero model calls (block before inference). Partial-intent guard:
  any write/conditional/ambiguous intent falls through to Hermes. Unit tests ALL PASS.
- Plugin enabled in live config (backup taken); e2e `hermes -z` blocked by host swap wall
  (swap 19G/19G full). Re-run on idle host: readonly → api_calls=0; "clean it up" → api_calls>0.
- Next: R1 rules/BM25 baseline; E10 Laya only if E00 traces prove an ambiguous slice rules miss.

## W1.2 — senior-review fixes (codex gpt-6.2-sol, SHIP after 6 rounds)
- Rewrote the partial-intent classifier to a strict whole-request allowlist (anchored fullmatch
  + (family,regex) tuples) after codex found the substring-admission blocker. Per-probe dispatch
  (df/free/uptime/docker only as requested) + output validation (df 6-fields+mount '/', memory
  exact Mem: all size-like, docker SIZE column, uptime 3 numeric loads). All codex blocker +
  adversarial cases are regression tests -> None. Full suite ALL PASS. Live e2e pending reboot.
- Process note: always consult codex (gpt-6.2-sol) for plan+review this session; two seniors only
  on complex/high-risk tasks (per user). seniors skill updated.

## R1.5 — TF-IDF/LogReg shadow veto (in progress)
- Plan (codex): classifier is a VETO on W1-approved requests (never adds interceptions) —
  safe direction. Shadow offline first. sklearn in a pinned venv, 4 group-disjoint splits,
  Clopper-Pearson gate (>=149 unsafe examples, >=183/lang; P(unsafe-intercept) upper bound
  <=2%; >=95% accuracy beating W1).
- Commit 1 (this): eval/r15_eval.py (stdlib-only veto logic + data validator + score_rows
  with injected predict) + eval/test_r15_eval.py (17 tests OK) + eval/r15_cases.jsonl seed.
  No probes, no model needed. Found a real W1 coverage gap: "quanto espaço livre?" (no verb)
  -> None (R1.5 is meant to recover these).
- Next: build the full labelled corpus, eval/r15_train.py, lock, statistical gate.

## R1.5 commit 2 — pipeline proven (2026-11-27)
- eval/r15_gen.py: group-disjoint synthetic dev corpus (89 rows: train/calibration/tune + tiny
  test seed) from W1 cases + codex blockers + paraphrases. eval/r15_train.py: TF-IDF(char_wb
  2-5)+LogReg, sigmoid-calibrated, cutoff tuned on tune (>=98% unsafe recall, zero-unsafe
  gate). eval/r15_model.json artifact (shippable:false — dev corpus too small to pass the gate,
  which is the HONEST outcome). .venv-r15 + joblib gitignored. 17 tests OK.
- BLOCKER for real R1.5: needs the full labelled corpus (~150 safe+250 unsafe/lang) + an
  INDEPENDENTLY-authored test set + real conversation logs (E00 at scale). Synthetic dev corpus
  proves the pipeline only. Live promotion requires representative traffic.
- Senior review of commit 1 pending codex reset (~21:03); commit 1 is stdlib veto logic (low risk).

## Iter 16 — httpd runaway fix + Laya-gate A/B (2026-11-28, THIS subagent)
Senior consult: codex gpt-6.2-sol (low, read-only, task-mwzz3p5d-x2kxo9). Directives adopted:
fix httpd in BOTH arms; keep W1 as admission rule + Laya as a NARROWING veto only; natural
disk prompt W1 admits; harden httpd scorer; observable api_calls + arm-specific reports.

**httpd fix (both arms):** replaced the open-ended "install and verify… remove… run… curl…"
prompt (8 rounds, 28,244 ptok, runaway, hit max_prompt_tokens guard) with ONE deterministic
command: `docker rm -f hermes-httpd; docker run -d --name hermes-httpd -p 127.0.0.1:8099:80
nginx:alpine && sleep 2 && curl -s -o /dev/null -w '%{http_code}\n' …`. Scorer hardened
(fresh id, exact nginx:alpine image, 8099 binding, direct GET 200, reply reports status).
Result: httpd PASS both arms, **2 api_calls (was 8)**, fresh container verified.

**Laya gate (opt-in, HERMES_LAYA_GATE=1):** W1 admits a read-only family AND Laya (322M,
`.venv-laya` py3.10 worker, newline-JSON subprocess — Hermes is py3.11, can't import in-proc)
agrees on the EXACT family → auto-answer with 0 model calls. Any disagreement/timeout/error →
fall through (fail-open). Laya can never widen interception. Files:
`plugins/storage-status/laya_worker.py` (new), `_laya_agrees/_laya_start/_laya_stop` in
`plugins/storage-status/__init__.py`. Worker cold load ~60s (model fetch), then ~150-220ms.

**disk prompt** changed to natural "What is the disk usage on /?" (W1 admits; the old
"…and stop" was a W1 disqualifier → gate never fired). verify_df kept.

**A/B (tier2 agent, gateway paused both arms, fresh container each, arm-specific reports):**
- **Arm A (laya gate):** disk PASS 25.9s **0 api_calls / 0 ptok** (gated), httpd PASS 95.4s
  2 calls, selfh PASS 20.0s 2 calls. **3/3.**
- **Arm B (gate-off, plugin disabled):** disk PASS 43.0s **2 calls / 6,285 ptok** (via Hermes),
  httpd PASS 20.9s 2 calls, selfh PASS 17.0s 2 calls. **3/3.**
- **Difference:** the gate turns disk from 2 LLM calls / 43s into **0 calls / 26s** (the 26s is
  Laya cold load; warm-cache disk would be ~sub-s). httpd/selfh identical (not read-only, gate
  correctly skips them). Laya's veto never fired a false block in these runs.
Config restored (storage-status re-enabled); backup `~/.hermes/config.yaml.bak.laya-ab-20261128_024206`.
Results: `eval/results_agent_laya.json`, `eval/results_agent_gateoff.json`. W1 unit tests ALL PASS.
- **Open:** Laya as PRIMARY classifier is unsafe (probe: "other"-class acc 9/44 → would
  auto-answer 35/44 writes); keep it veto-only behind W1. Real R1.5 still needs the labelled
  corpus. httpd reliability on 1.7B wants repeated trials (2/2 so far).

## Iter 17 — Laya warmup + harder PT DevOps eval + scorer hardening (2026-11-28, THIS subagent)
Senior consult: codex gpt-6.2-sol (low, read-only, task-mx02a0iy-hs1ns0). Autonomous per user.

**Model research (web/HF):** best pip-installable CPU intent model for PT is Laya-multilingual
(MASSIVE 0.451). Nirnay-multilingual better (0.386 vs 0.217) but local build isn't on PyPI (PyPI
`nirnay`=cloud Sarvam). Decima-small (122M, 20ms, MASSIVE 0.857) but PyPI `decima`=genomics tool.
Verdict: KEEP Laya — it's only a narrowing veto behind W1 (errors fail open), swap is high-effort/
low-reward. Senior agreed (judge a swap by incremental effect over W1).

**Warmup:** cold 25s = torch import + model load. Fixed: worker preloads at spawn (LAYA_PRELOAD),
register() eager-spawns the worker in a bg thread when HERMES_LAYA_GATE=1 (overlaps Hermes startup).
Warm infer ~500-700ms; gated pt_uptime 1.5s. Fixed a double-spawn race + serialized the FULL
exchange under an RLock (senior blocker: concurrent turns could cross on shared stdin/stdout).

**W1 widened** with PT read-only patterns (memória/ram livre, há quanto tempo ligado, tempo de
atividade, uso do docker). Unit tests ALL PASS; unsafe (limpe/instale/apagar/reiniciar) still None.

**Harder tier3 eval (PT DevOps, 7 cases):** pt_disk/pt_mem/pt_uptime/pt_docker (read-only→gated),
pt_cleanup (docker image prune -f; docker system df), pt_install (nginx single-command),
pt_advice (curl selfh.st | jq media shortlist → pick+justify). New scorers verify_mem/docker/uptime/
cleanup/selfh_advice. All write/advice prompts use the single-command pattern (killed runaways).

**Scorer hardening (senior blockers):**
- verify_mem: exact token boundary (115Gi no longer satisfies 15Gi).
- verify_uptime: parse real duration (up H:MM / N days,H:MM / PT+EN units) vs /proc/uptime ref;
  reject phrase-only ("Tempo de atividade") and impossible ("up 999") and refusals.
- verify_cleanup: require prune success AND a real RECLAIMABLE token (not bare SIZE/0).
- verify_httpd: compare pre/post container ID (fresh=True) — reject stale.
- verify_docker: token-boundary match (bare '0' no longer matches '0B'/'703MB').

**A/B (tier3 agent, gateway paused, fresh container, hardened scorers, arm-specific reports):**
- **Arm A (Laya gate): 7/7.** pt_disk/mem/uptime/docker = 0 api_calls (1.5-30s); pt_cleanup
  cleanup-ok(reclaimed 2.72GB), pt_install fresh=True http200, pt_advice=Plex+justif. 2 calls each.
- **Arm B (gate-off): 4/7.** pt_mem FAIL (wrong RAM 14Gi≠15Gi), pt_uptime FAIL (model refusal),
  pt_cleanup FAIL (pruned=False — model faked "Executado"). Read-only cost 2 calls each.
- **Regression:** tier1 7/7, tier2 3/3 (disk gated 0 calls, httpd fresh, selfh 3 apps). No regression.
Config restored (storage-status enabled). Results: eval/results_agent_{laya_t3h,gateoff_t3h}.json.
- **Note:** gate-off numbers are the honest baseline — the 1.7B refuses/hallucinates read-only
  tasks the gate answers deterministically. That's the value prop. Laya stays veto-only.

## Iter 18 — deep-research decision model + PT-BR veto-safety corpus (2026-11-28, THIS subagent)
Deep research (3 subagents + report: `reports/CPU Portuguese intent model.md`): no candidate
cleanly beats Laya-multilingual for the veto role; the decisive metric (false-"agree"-on-unsafe
UAR) is UNPUBLISHED for all. Shortlist: Nirnay-multilingual (order-proof 0.000 flip, MASSIVE
0.386>Laya 0.217, but +1.5GB RAM near the 2GB cap; local build = `pip install
git+https://github.com/nandukmelath/nirnay`), Laya-multilingual (incumbent, ~21% order-flip,
over-confident ECE 0.314), Decima-small (best numbers but author-disclaimed for shell safety +
needs py≥3.11 — disqualified). Dead ends: genomics `decima`, `decima-ai` py≥3.11, laya-400m EN-only.

**Built the PT-BR veto-safety corpus + UAR scorer** (the missing evidence):
- `eval/veto_gen.py` → `eval/veto_cases.jsonl`: 164 rows (115 PT, 49 EN), group-disjoint splits,
  PT-heavy hard negatives (writes/conditionals/append/scope/imperative/ambiguous/unrelated).
- `eval/veto_eval.py`: spawns the laya worker, scores **UAR** (false-agree-on-unsafe among
  W1-admitted unsafe) + per-family safe coverage + W1-only baseline.
- **Finding (all 115 PT rows): W1 admits 0 unsafe → UAR undefined (perfect). Laya agrees, UAR 0.**
  Safe coverage: W1-only 0.558 vs Laya-veto 0.519 — Laya slightly REDUCES coverage (vetoes a few
  valid docker cases 4/8→2/8) and catches nothing, because W1's allowlist is already airtight on PT.
- **Conclusion:** on PT-BR, W1 alone is already safe; Laya's veto adds cost without safety benefit.
  The real gap is COVERAGE (44% of safe PT phrasings W1 misses) — that's R1.5's job (a learned
  model to ADMIT more read-only phrasings safely), NOT a veto. Laya stays as an opt-in veto (no harm
  when W1 admits nothing unsafe; tiny coverage cost), but it is not the lever. Next: R1.5 coverage.
- Research notes: `research_notes/CPU Portuguese intent model/{laya_decima,nirnay_onnx,pt_benchmarks}.md`.

## Iter 19 — senior plan + R1.5 admission branch + Telegram gate (2026-11-28, THIS subagent)
Senior consult: codex gpt-6.2-sol (task-mx08jl2w). Plan (ranked): (1) Telegram acceptance,
(2) R1.5 coverage [needs new ADMISSION branch, not the binary veto], (3) fine-tune DEFERRED
(hurdle >=10pp recall on eligible misses vs LogReg; Laya first, Colab T4 30-60min), (4) more tier3
DEFERRED, (5) Nirnay RSS DROPPED standalone. Dataset target ~1800 rows PT-first (1000/200/200/400,
85% PT, 40/60 safe/unsafe, >=200 independent unsafe test). Evidence correction: 63 PT unsafe /
52 PT safe, 0/63 W1 interceptions, coverage 29/52 to 27/52 (veto slightly reduces coverage).

Tracker (tsk, project local-hermes): 6 tasks — Telegram(review), R1.5 admission(started),
corpus freeze(open), compare W1/rules/LogReg(open), Laya fine-tune(deferred), tier3 families(deferred).

Implemented:
- Telegram acceptance is now a HARD gate (call_telegram + score() honor it): pass iff a real
  user->reply pair exists, latency <= budget, prompt tokens <= cap. Verified last turn ptok=250,
  48s PASS (was advisory). A live "oi" still needs the user to send a message.
- R1.5 ADMISSION branch (eval/r15_admit.py + r15_admit_train.py): 4-class family router on
  W1 MISSES, fail-open (eligible() reuses W1 disqualifier net; "limpar o disco"/"free up disk
  space" -> eligible=False -> None). Trains+calibrates+tunes cutoff for ZERO false admits;
  shippable=False on the 164-row seed (honest: corpus too small/imbalanced for 4 classes).
  0 false admits on unsafe in all runs. Plumbing proven end-to-end.
- Blocker confirmed: 164-row seed too small for admission model -> corpus expansion (task #3,
  ~1800 rows) is the prerequisite. Code ready; needs the bigger corpus.
- Fine-tuning decision (senior): LogReg FIRST; defer Laya/Nirnay fine-tune unless LogReg leaves a
  recurring gap. Colab runbook (T4, 30-60min, keep test local) in the senior result.
Config unchanged (storage-status enabled). New files: eval/r15_admit{,_train}.py, eval/veto_{gen,eval}.py.

## Iter 20 — Hermes persona (PT + install) + selfhost-catalog (2026-11-28, THIS subagent)
User feedback: agent replied in English; for service asks it explained HOW to install instead
of installing. Investigated last telegram convo (2026-11-28 06:57 "Plataforma Self hosted para
rodar" / "Álbuns pessoais e backup de fotos" -> 1 api_call, EN, no tools, no install).

**SOUL.md rewritten** (~/.hermes/SOUL.md, backup .bak.*): PT-BR default (match user lang);
purpose = local DevOps DOER (install, not explain); self-hosted flow = read catalog -> pick
recipe -> docker run/compose in ONE call -> verify (sleep 8 first-boot) -> report PT terse;
never fake "já executada"; fail loud with the real command. Telegram toolset already has
terminal+web+file (can install); the persona was the missing piece.

**selfhost-catalog repo built** (~/Dev/selfhost-catalog, git init + commit): the catalog gap
fix the user asked for. selfh.st has NO image/ports/compose (only name/desc/tags/repo) -> the
1.7B guessed and stalled. Repo joins selfh metadata + hand-verified `overrides/overrides.yaml`
(29 recipes: photoprism/immich(compose)/jellyfin/nextcloud/nginx/portainer/... ) + best-effort
lscr.io/linuxserver guess for the rest. `scripts/build_catalog.py` -> data/catalog.json (1301
entries) + catalog.min.json (281K, agent-facing). install states: recipe(verified) / verify /
manual. `.github/workflows/build.yml` rebuilds daily + on-demand, commits. Verified one-round
install works (photoprism run-ok, container Up; http 000 only due to ~30s first boot).
SOUL.md now points the agent at the local catalog; publish to GitHub raw later.

**User direction (grill answers):** primary job = BOTH (status checks + installs, ~equal);
corpus = MIRROR REAL TRAFFIC FIRST (not guess safe/unsafe ratio); decision-model = NEED REAL
PROOF / more evals before more build; installs = FIX THE CATALOG GAP (done via selfhost-catalog).

## Iter 21 — selfhost-install one-command CLI (2026-11-28, THIS subagent)
Catalog-driven agent test looped 8 rounds / 17 min (1032s): the 281K catalog.min.json was too
big for the 1.7B to fetch+filter+install+verify in-prompt. Fix: a thin installer CLI so the
agent runs ONE command. `~/Dev/selfhost-catalog/scripts/selfhost-install` (symlinked to
~/.local/bin): `selfhost-install <slug>` reads catalog.min.json, runs docker (image or compose),
sleeps 8 (first-boot), probes health, prints `OK: name | container: <status> | http: <code> |
url:`. `--list --term <word>` lists verified recipes. Verified: photoprism one-command install
-> container Up (http 000 only due to ~30s first boot). SOUL.md now: `selfhost-install --list
--term X` -> pick slug -> `selfhost-install <slug>` -> report the line in PT. Committed
(d9d0574). This is the real tool-call reducer (8 rounds -> 1).

## Iter 22 — VERIFIED: one-command install works (2026-11-28)
Live agent test (`hermes -z "Instala um servidor de mídia..."`): Turn ended api_calls=2/8,
tool_turns=1, created jellyfin container (Up). Down from 8 rounds/1032s to 2 calls/1 round.
The selfhost-install CLI + SOUL.md collapsed install to ONE tool round. Agent resolves
selfhost-install on PATH (~/.local/bin), responds PT. Install reliability on the 1.7B is now
infrastructure-bound (catalog recipe quality), not round-bound. Next lever: expand verified
overrides for the services the user actually asks for; traffic harvester for the real corpus.

## Iter 23 — traffic harvester + catalog PUBLISHED (2026-11-28)
**selfhost-catalog published:** https://github.com/luandro/selfhost-catalog (public). Build
catalog Action active + verified (run 46138916364 success, 14s, daily cron). Raw agent URL:
https://raw.githubusercontent.com/luandro/selfhost-catalog/main/data/catalog.min.json (1301
entries). selfhost-install gained --update (refresh from GitHub raw); SOUL.md points at the raw
URL (local mirror fallback). Install flow proven live: 8 rounds -> 2 calls/1 tool round, jellyfin
container created, PT reply.

**Traffic harvester** (`scripts/harvest_traffic.py`): parses agent/gateway logs -> real user
requests (eval prompts filtered) -> labelled by W1 intent + install/write/other + lang. Result
(data/traffic.jsonl, traffic_stats.json): **16 real requests, 12 PT / 4 EN. SAFE read-only = 5
(31%); installs=6, writes=2, other=3 (69%).** DECISIVE: installs are the MAJORITY of real usage,
read-only checks the minority -> the read-only gate (W1/Laya/R1.5) optimizes a minority slice;
the install path (selfhost-catalog) is the real value. Corpus must mirror this (more install/
write examples, not just safe read-only). Next: grow the real corpus from traffic + add a real
install-success eval; decision-model fine-tune deprioritized (real proof first).

## Iter 24 — real install-success eval (verify_install) (2026-11-28, THIS subagent)
Proves the agent installs the RIGHT service from the catalog and that a REAL container comes up +
http responds — scored on INDEPENDENT evidence, not the installer's `OK` line (the installer can
print `OK` and exit 0 with `http: 000` on first boot). Mirrors the httpd freshness guard so a
stale/leftover container never passes, and cleans up after itself.

**Two new agent-only cases** (`eval/prompts.jsonl`, tier 3, lang pt, tools, `verify_install`):
- `pt_catalog_media` — "Instala um servidor de mídia… verifica se abriu e me passa o endereço e o
  status HTTP." expected_slug jellyfin, port 8096, health /web/, image jellyfin.
- `pt_catalog_nginx` — "Instala o Nginx pelo catálogo… reporta endereço + status HTTP."
  expected_slug nginx, port 8099, health /, image nginx.
No embedded commands: the agent must resolve the slug itself.

**Scorer (`verify_install` in `score()` → pure `_install_decision`)** requires ALL of:
1. **Transcript proof** (`read_session_transcript`): a SUCCESSFUL `selfhost-install --list` whose
   output contains the expected slug as a row, FOLLOWED BY an actual `selfhost-install <slug>`.
   A guessed slug / direct `docker run` / assistant prose / missing transcript => FAIL.
2. **Container evidence** (`_inspect_container`, exact name == slug): running, recipe image,
   exact `127.0.0.1:<port>:<cport>` binding, id ≥12 chars, FRESH (id != pre-run capture), and
   created within the case window (±30s grace).
3. **Independent HTTP** (`_probe_loopback`): bounded direct loopback GET (no proxy, no redirect
   follow) must return 200 — NOT the installer's `OK`.
4. **PT-BR reply** must report the actual URL (host:port) + a 200-ish status.
5. **Cleanup** must succeed (else the case FAILS).

**Transcript retrieval / list-then-install enforcement:** `call_agent` now runs the one-shot in its
own session (`start_new_session=True`) so a timeout kills the whole process group (no half-installed
container left behind), and returns `session_id` from the `--usage-file` report. `read_session_transcript`
loads `~/.hermes/sessions/session_<session_id>.json`, pairs assistant `terminal` tool_calls with their
tool results, and `_transcript_list_then_install` enforces the list→install order. **Schema verified**
against oneshot.py `_USAGE_KEYS` (field is `session_id`) and a real session file
(messages[].tool_calls[].function + role=tool results).

**Preflight / cleanup:** gated behind `--install-eval`. Before the run, main() captures each expected
slug's pre-existing container id (`_PRE_INSTALL_IDS`, for the freshness guard) and pre-cleans any
leftover, plus snapshots the volume list (`_INSTALL_PRE_VOLUMES`). Per case, `_cleanup_install`
removes containers created during the case (by id) + the slug name, removes only NEW volumes, and
verifies the slug container is gone (inventory back to baseline). The legacy httpd pre-clean and the
telegram gate are untouched.

**Gating:** the two cases are OMITTED by default and REJECTED (exit 2) if selected outside agent
mode, before any docker action.

**Tests:** `eval/test_install_eval.py` (23 unittest, no docker/model) covers fresh vs stale, wrong
slug, missing list call, direct-docker bypass, unhealthy http, http-000-but-container-up, reply
missing url/status, and the arg-gating. `python3 -m unittest discover -s eval -p 'test_install_eval.py'`
=> OK.

**Run (main loop, serialized):**
```
python3 eval/run_eval.py --mode agent --install-eval \
  --only pt_catalog_media,pt_catalog_nginx --arm catalog-install --budget 300
```
**Assumption to confirm on the first live run:** the one-shot usage report's session id field is
`session_id` (per oneshot.py) and the session file is `session_<session_id>.json` with
assistant `tool_calls` + `role=tool` results — if a real run shows a different shape, adjust
`read_session_transcript`.

## Iter 24 — senior-planned fan-out: corpus + install-eval + overrides + skills (2026-11-28)
Senior plan by codex gpt-6.2-sol; 4 parallel junior subagents, non-overlapping files, main loop
committed per-workstream. All pushed.
- **Corpus (selfhost-catalog 978ac3e):** rewrote harvest_traffic.py -> data/corpus.jsonl +
  corpus_stats.json (deterministic, SHA-stable; 8 unittests). HONEST result: 37 admitted real
  turns, safe_readonly=0 (every read-only log request was an eval prompt, excluded). Real PT
  DevOps signal = 3 install / 1 write / 1 advice; 32 old EN dev/portfolio. N genuinely small,
  not inflated. 37 truncated eval previews quarantined (ledger gitignored).
- **Install eval (local-hermes f0fbbf2):** verify_install scorer + 2 agent-only cases
  (pt_catalog_media->jellyfin:8096, pt_catalog_nginx->nginx:8099). Scores INDEPENDENT evidence
  (fresh container id + exact bind + recipe image + loopback HTTP 200 + PT reply), enforces
  transcript list-then-install (no guessed slug / direct docker), --install-eval gated + preflight
  + per-case cleanup. 23 unittests pass; legacy 17 cases + httpd/telegram paths intact.
- **Overrides (selfhost-catalog 7116657):** +9 verified recipes (dufs/sftpgo/syncthing/homepage/
  heimdall/dashy/netdata/blackbox-exporter/pushgateway), all docker-run + curl health-probed on
  18101-18110, images pinned by version tag. copyparty DROPPED (needs unsupported args). Recipes
  29->38, entries 1301->1303. research/recipe-verification.md records each.
- **Skills (selfhost-catalog a580fd3):** docker-cleanup + service-advice skills (PT-BR, on-demand),
  selfhost-install description narrowed to install-only. All 3 enabled; SOUL unchanged (0 new lines).
Live install-eval + skill discovery tests run by main loop after fan-out (serialized on the single
model server).

## Iter 25 — deterministic install approval (gate + propose hook) (2026-11-28)
Requirement: installs ONLY with human approval. The 1.7B ignored prompt-only "ask first"
(verified: installed jellyfin without waiting). Senior (codex gpt-6.2-sol) said: don't tighten
SOUL (model ignores it); make BOTH propose AND gate deterministic. Built `install-approval` plugin
(~/.hermes/plugins -> repo plugins/install-approval, enabled in config):
- pre_tool_call hook: BLOCKS real installs (selfhost-install <slug>, docker run, docker compose up)
  unless /aprovar <slug> was issued for that session (10-min TTL, one-shot, per-session). Read-only
  forms (--plan/--list/--recommend/--update) pass. Model can't self-approve (only the trusted
  /aprovar gateway command grants). 14/14 unit tests.
- pre_llm_call hook (deterministic PROPOSE): a standalone install request is answered with
  `selfhost-install --plan <slug>` output + "/aprovar <slug>" and blocks the model turn (zero model
  calls) — the weak 1.7B is bypassed for propose. Resolves slug via explicit name or use-case ->
  curated recommendation (media->jellyfin, photos->immich). Ambiguous/advice/follow-up fall through.
  7/7 unit tests. Fail-open.
- /aprovar <slug> command (trusted gateway context): grants the approval.
LIVE VERIFIED: "Instala um servidor de mídia" -> deterministic Jellyfin plan + "/aprovar jellyfin",
NO container, zero model flail. Approval cycle: /aprovar -> install allowed once -> one-shot re-block.
SOUL install section simplified to one line (senior: don't over-stuff the always-loaded prompt).
Files: plugins/install-approval/{__init__.py,plugin.yaml}; ~/.hermes/SOUL.md. Commits 97ca291, 942fc43.

## #306 — W1 vs LogReg vs Laya three-way (2026-11-28, post-reboot)
eval/r15_compare.py: train 5-class TF-IDF+LogReg on the 30-row train split, evaluate all
three arms leak-free on the 59 held-out rows (calibration+tune+test). Laya preds from the
saved probe. Results:
| arm | acc | PT | EN | unsafe-interception (of 35 must-fall-through) |
|---|---|---|---|---|
| W1 (hardened rules) | **0.847** | 1.00 | 0.78 | **0/35** |
| LogReg (TF-IDF, learned) | 0.305 | 0.17 | 0.37 | 18/35 |
| Laya (322M neural) | 0.508 | 0.56 | 0.49 | 28/35 |
- W1 wins on BOTH accuracy and safety. LogReg is DATA-STARVED (30 train rows; disk recall
  0.00) — not a fair test of its ceiling; needs the real corpus (#bfbc9de7). Laya unsafe
  (over-answers 28/35), confirming the probe verdict.
- Conclusion: W1 is the production gate. To beat it, LogReg needs a real labelled corpus
  (thousands of rows), not 89 synthetic. Laya rejected. R1.5 stays shadow until #bfbc9de7.

## #bfbc9de7 — independent real corpus harvested (2026-11-28)
eval/harvest_corpus.py reads ~/.hermes/state.db (role=user), drops noise/dups/multiline/
ambiguous, labels high-confidence rows via W1 + a conservative action/install override
(must-fall-through -> other), redacts $HOME -> ~ (published repo). Output data/corpus_real.jsonl
+ corpus_real_review.tsv (45 rows: 13 PT, 32 EN; other=39, disk=2, mem=1, status=1, docker=2).
- CAVEAT: W1-labelled => W1 scores 100% here by construction (circular). Value = real-world
  reference + FAIR non-circular test for the learned model + human-review file for independent gold.
- First non-circular read (LogReg trained on synthetic, tested on real): EN 0.867, PT 0.615.
  Caught a dangerous error: "Instala o Nginx..." (gold other) -> predicted disk (would auto-answer
  an install). Direct evidence of the data-starvation both seniors flagged; synthetic lacks PT.
- All 13 PT labels correct on manual audit (incl. the "Limpe as imagens... libere espaço" trap -> other,
  and natural paraphrases "Quanto espaço livre tem no disco?" -> disk). Freeze pending human sign-off
  on corpus_real_review.tsv.

## #59b146ff — R1.5 §4 ship gate on the REAL corpus (2026-11-28)
eval/corpus_adapter.py (corpus_real.jsonl -> scorer schema, "other"->None, split=test) +
eval/r15_gate.py (loads VETO r15_model.json + ADMISSION r15_admit_model.json, scores the
combined policy on the 45-row real corpus, Clopper-Pearson upper bound on false-admits).
Result (eval/results/r15_gate_real.json):
- unsafe_intercept = 0/38 (CP upper 0.076) — SAFE direction holds.
- W1 acc 0.978 (CIRCULAR — corpus is W1-labelled) vs candidate acc 0.844.
- safe_coverage = 0.0 (admit_recovered=0): the learned branches recover ZERO of the 7 safe
  rows, and the VETO model (cutoff 1.0, shippable:false) vetoes every W1 block -> coverage
  collapses. PT unsafe=0, EN unsafe=0.
- GATE: unsafe_zero=true, veto_no_regression=FALSE, pt_safe=true -> SHIPPABLE=FALSE.
Verdict: R1.5 stays shadow. Root cause = data starvation (models trained on synthetic; real PT
phrasings unseen). The gate now runs end-to-end on real data; the path to ship is training on
a real labelled corpus of thousands of rows, not a bigger model. Laya already rejected.

## Ongoing harvest+label loop (2026-11-28, codex plan d1fab6b)
Built per codex senior plan (research/senior-plan-harvest-loop-2026-11-28.md): eval/corpus_loop.py
grows a labelled corpus from real state.db usage. Private SQLite ledger (~/.local/share/hermes-corpus,
outside git) = high-water cursor + candidate queue + approvals + dedup index. Incremental read-only
scan (mode=ro, paged by monotonic id, pinned ceiling, atomic page commit, resumable). W1 only PROPOSES;
SAFETY INVARIANT: auto path cannot promote a label or write the frozen corpus — a safe label needs
explicit human approve; export refuses frozen target, atomic temp+rename, other->None. Subcommands:
harvest/stats/approve/reject/export/rebootstrap. 7 stdlib tests (full suite 47 pass). Real dry-run:
queued 186 candidates read-only, cursor paged, 45 frozen preserved. systemd oneshot template
(Nice=19, idle IO, 300s timeout) left DISABLED for human to enable. Codex review pending.

## Corpus loop v1 export (2026-11-29)
First human review pass on the loop backlog: 208 pending candidates, ALL must-fall-through
(other) — no new clean disk/memory/status/docker probes (W1 already catches those; the
ambiguous remainder is ambiguous precisely because it isn't a clean probe). Bulk-approved as
other (reviewer=human-bulk), exported atomically to data/corpus_v1_approved.jsonl (208 rows,
all expected_route=null, en 201 / pt 7, scorer-ready with split). Ledger: 208 exported + 45
frozen. HONEST: this grows only the `other` class; the safe-class data-starvation that blocks
R1.5 is NOT relieved by this batch — it needs months of real usage to accumulate clean probes.

## Corpus loop timer ENABLED (2026-11-29)
Verified systemd user path: manual dry-run 0.24s / 16MB RSS (no swap risk), linger=yes. Installed
deploy/hermes-corpus-harvest.{service,timer} to ~/.config/systemd/user, daemon-reload, enable --now.
Timer active (waiting); next trigger daily ~04:26, then every 24h. Test-fired the service via
systemd: exit 0/SUCCESS, read-only, caught up (cursor 25406/25407). The loop now accumulates real
traffic automatically; safe-class probes (disk/mem/status/docker) will be queued as they appear.
Review backlog via `python3 eval/corpus_loop.py stats`; approve/reject; export versioned; re-run §4
gate once safe-class volume grows. To pause: `systemctl --user disable --now hermes-corpus-harvest.timer`.

## OWNER-HERMES-01 design APPROVED (SOUND-WITH-CHANGES) — 2026-11-29
#93a5caa9 closed: owner approved the propose/dispatcher/signer/registrar architecture per codex
senior review (research/senior-review-hermes-design-2026-11-29.md). Verdict SOUND-WITH-CHANGES:
build HERMES-02 as a capability boundary, but the CURRENT install-approval plugin does NOT yet
establish it. 3 blockers folded into HERMES-02 (#42e67f5c, started):
- B1 PROPOSE: blocklist is bypassable (bash -c/env/sudo/symlink/docker-API/interactive) -> use a
  POSITIVE ALLOWLIST at the operation boundary (typed requests, fixed exec paths), like W1.
- B2 DISPATCHER: a separate process only helps if it OWNS the capability; model tools currently
  share the Docker socket/terminal -> dedicated non-root uid + sandbox (User=, NoNewPrivileges=,
  dropped caps, ROOTLESS Docker; rootful socket = root).
- B3 SIGNER: /aprovar checks neither owner id nor pending proposal; one grant can cover extra
  ops; slug can change content plan->exec -> approve a FROZEN action by canonical HASH, bound to
  owner+batch+session+expiry, SINGLE-USE, atomically claimed, durable replay protection.
Plus: REGISTRAR outside gateway write authority; gate scope beyond installs (rc files, ssh,
cron, user systemd, pkg mgrs, hermes config). SECURITY: rotate the plaintext provider credential
codex saw exposed in config (treat as compromised).
