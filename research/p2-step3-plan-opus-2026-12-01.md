# P2 Step 3 — private evidence stream: file-level plan (HEAD 325570f)

## Context
Step 3 adds a private, append-only evidence stream with `attempt_id`, `deployment_id` and opaque
refs. It also removes the kwargs provenance fallback, so the `source` path is the only approval
path. The proposed split was checked against the installed Hermes (`~/.hermes/hermes-agent` @ 02f83f432d).
Three facts change the plan:
1. `/aprovar` is a gateway plugin command (`gateway/run_inbound_hooks.py:318-324`). There is no LLM
   turn, so `pre_llm_call` never runs before it. An approval always gets its **own** attempt.
2. Hermes always sets `turn_id` (`agent/turn_context.py:644-646`) and passes it to both `pre_llm_call`
   (`turn_context.py:926-937`) and `pre_tool_call` (`hermes_cli/plugins.py:1166-1168`). The parent
   attempt can be **derived** from it, so no `session_id` map is needed.
3. The VM has no Hermes, and `gateway.session` needs the Hermes venv (it imports `ruamel`). Deleting the
   fallback breaks 5 VM call sites (`guest-test.sh:223,240,288,314,350`) plus `deploy/container-test/smoke.py:27`.

## 3.0 Prerequisite: step-1 leftovers still at HEAD (do first, or the no-raw-ids tests fail)
- `adapter.py:38-40`: hardcoded real IDs as defaults. Make the default `""`.
- `adapter.py:201-204`: the approval audit detail has raw `owner`, and the hash comes from a second `_broker()._read()`. Use `owner_ref` via `ref()` and take the hash from the grant that `approve` returns.
- `eval/hermes02_safety.py:46`, `hermes02/e2e_hello.py:11,15`, `deploy/container-test/smoke.py:17,27`: real IDs. Use `424242`/`999`.
- `broker.py:226`: `deployment_id` comes from env. Read it via `evidence.deployment_id()` (file) instead.

## Files

### NEW `hermes02/evidence.py`
- `state_dir()` = `HERMES02_STATE` (default `/var/lib/hermes02`). `deployment_id()` reads `state/deployment_id`; if it is missing or empty, raise `EvidenceUnavailable`.
- `EvidenceWriter(producer)`, a **process-level lazy singleton** per producer via `get_writer(producer)`. A writer per call would create one file per call.
  - On init, load `deployment_id` and `evidence/ref.key` (exactly 32 bytes). Raise `EvidenceUnavailable` if either is missing.
  - `stream_epoch = uuid4().hex`. Open `evidence/<producer>.<stream_epoch>.jsonl` with `O_WRONLY|O_CREAT|O_EXCL|O_APPEND`, mode `0640`, then `fchmod`.
  - Write `producer_seq=0` as kind `stream_open` (it carries `versions`). An empty or headless file then shows up as a gap.
- `emit(kind, *, attempt_id, event_key, parent_attempt_id=None, action_id=None, action_hash=None, **fields)`:
  - Take a `threading.Lock`, because the gateway runs handlers on a pool (`run_inbound_hooks.py:306-308`).
  - Assign `seq`, then make a single `os.write` of one line followed by `fsync`. Raise `EvidenceUnavailable` on any OSError.
  - Keep an in-memory `seen` set so a repeat `event_id` in the same process is a no-op. Dedup across processes is done by the joiner.
- `event_id = "ev_" + sha256(deployment_id|kind|event_key)[:32]`. `event_key` is **semantic, never seq**:
  - proposal: `action_id`
  - approval_decision: `action_id|attempt_id|decision|reason`
  - claim: `action_id`
  - outcome: `action_id|status`
  - reconcile: `action_id|decision`
  - ingress / route_decision: `attempt_id`
  - This makes a repair re-emit hash to the original `event_id`.
- `ref(kind, raw) = "r_" + hmac_sha256(key, f"{kind}:{raw}")[:24]`. Add `ref_key_id = sha256(key)[:8]` to the envelope so refs from different keys are never joined.
- `attempt_for_turn(turn_id) = "at_" + hmac(key, "turn:"+turn_id)[:24]`.
- `attempt_for_command(update_ref)` uses `"cmd:"+update_ref`.
- `attempt_for_tool(tool_call_id)`.
- `new_attempt()` returns `"at_" + uuid4().hex[:24]`. Use it only when there is no stable key.
- Envelope `hermes02_evidence.v1`: the fields you listed, plus `ref_key_id`.
  - `versions`: `git_sha` and `dirty` come from `state/build.json`; use `"unknown"` if it's missing (do not fail closed on metadata).
  - `catalog_digest` is the sha256 of the catalog file, cached by mtime.
  - `policy_version` is a constant in the adapter. `model_digest` is `null`.
- `load_streams(dir)` (pure, also used by the joiner) yields `(path, records, torn_tail: bool)`. It tolerates a torn last line.
- `repair_projections(broker, writer, existing_event_ids)`:
  - For each pending entry with no `proposal` event, emit it from the stored `attempt_id`.
  - For each grant with no `approval_decision granted` event, emit it from the grant's `attempt_id`.
  - Mark both with `repaired: true`. Return a count. A rerun emits 0.

### `hermes02/broker.py`
- `propose(..., attempt_id)` stores `attempt_id` in `pending[...]` (`:166-172`).
- `approve(action_id, prov, attempt_id)` stores `attempt_id` plus a file-based `deployment_id` in the grant (`:217-227`), and **returns** the grant dict.
- `granted_actions` (`:257`) also requires a non-empty `attempt_id` and returns it.
- `claim` (`:325-329`) copies `attempt_id` and `deployment_id` into `spent`. `spent_actions` returns them.
- Old grants without `attempt_id` can no longer execute. That is acceptable: the TTL is 10 minutes, and the VM always starts fresh.

### `hermes02/adapter.py`
- **Delete `:90-105`.** With no `source`, return an empty `Provenance` with `fresh_native=False`.
- Add `SOURCE_READ_FIELDS = ("platform","chat_id","chat_type","user_id","is_bot","message_id","profile","delivered_via_upstream_relay")`.
  - If `source` is present but lacks any of these fields (use `hasattr`), the provenance is `fresh_native=False` with `reason="source_schema"`. Fail closed.
  - Replace the `getattr(..., default)` calls at `:69-82` with direct attribute reads after the guard.
- `on_pre_llm_call` (`:157`):
  - `w = get_writer("gateway")`. `aid = attempt_for_turn(kwargs["turn_id"])`; if `turn_id` is empty, use `new_attempt()` and `reason_code="no_turn_id"`.
  - Emit `ingress(ingress_type=message, sender_ref=ref("sender", sender_id), fresh_native=null)`. There is no `message_id`/`chat_id` in this hook, so there is no `update_ref`.
  - Non-install message → `route_decision(route=model, model_invoked="unknown")`.
  - Install → `broker.propose(..., attempt_id=aid)` → `proposal(slug, display_sha256)` → `route_decision(propose)`. AdmissionError → `route_decision(ignored, admission_rejected:<code>)`.
  - Writer unavailable on the **install path**: do not propose. Return a block with a "não consigo registrar evidência" message. On the **observation path** (non-install), log to stderr and return `{}`.
- `on_pre_tool_call` (`:176`): only when blocking, emit `route_decision(tool_blocked)` with `attempt_id=attempt_for_tool(tool_call_id)` and `parent_attempt_id=attempt_for_turn(turn_id)`. Best-effort: never let an evidence failure turn a block into an allow.
- `on_aprovar` (`:193`): see Q2 for the exact order.
- `register()` is unchanged.

### `hermes02/dispatcher.py` + `hermes02/run_dispatcher.py`
- `Dispatcher(broker, registrar, executor, writer)` and `dispatch(action_id, hash, prov, attempt_id)`.
- **Before `claim`:** ensure the approval projection by emitting `approval_decision granted, repaired=true` with the same `event_key`. A no-op if it's already in this process's `seen` set. If that emit raises, **skip the grant**: no claim, and it is retried next poll.
  - This makes "no execution without approval evidence" hold by construction, and covers a crash between `approve()` and the adapter's emit.
- `claim`, `outcome`, `reconcile` and `reject` emit evidence events next to the existing registrar appends (`:66,:165,:148,:172`). They carry `attempt_id` (taken from the grant, or from `spent` during reconcile). These emits are best-effort: the registrar stays authoritative, and the joiner reports a gap if one is missing.
- `run_dispatcher.py:71`:
  - Before `reconcile()`, call `evidence.repair_projections(broker, writer, existing_ids_from(load_streams()))`.
  - `drain` (`:50`) passes `g["attempt_id"]`.
  - If the writer is unavailable at startup, exit 2. The dispatcher must not run blind; this mirrors the `:66-69` guard.

### `install.sh` (`hermes02_deploy`, after `:71`)
- `install -d -m 2770 -o root -g hermes02 /var/lib/hermes02/evidence`.
- `deployment_id` and `evidence/ref.key`: create **only if absent or empty**. Write to a temp file in the same dir, `install -m 0640 -o root -g hermes02`, then `mv -n`. A rerun never touches them. The key is `head -c 32 /dev/urandom`.
- Write `build.json` (`git_sha`, `dirty` from `git -C "$DIR"` when available) on every run, `0644`.
- Document the change in `docs/` and `FINDINGS` in the same commit.

### `eval/evidence_join.py`: minimal step-3 slice (see Q3)
- New `validate_streams(dir, broker=None, forbidden=())` returns `{violations, gaps}`. `main` gets `--evidence DIR` and `--forbid STR...`.
- The step-2 `join()` stays unchanged.

### VM (`deploy/vm-test/guest/guest-test.sh`) and container smoke: required in step 3
- Remove `HERMES02_ALLOW_KWARGS_FALLBACK=1` and `HERMES02_DEPLOYMENT_ID` (`:193,:222-223`). `install.sh` now creates the file.
- Convert the 4 `on_aprovar(...)` calls to pass `source=` and `session_id=`. Build the source from `adapter.SOURCE_READ_FIELDS` with `SimpleNamespace`, and give `platform` a `.value` of `"telegram"`.
  - The wrong-sender call uses `user_id`/`chat_id` `999999`.
  - Give each call a distinct `message_id`. Replay reuses the same `message_id`, which tests deterministic attempt dedup.
- Add one required check, `evidence_stream_valid`: run `python3 -m eval.evidence_join --evidence /var/lib/hermes02/evidence --broker ... --forbid 424242 999999` in the guest. It is cheap, and it is the only proof that the cross-uid `2770`/`0640` layout works.
- Apply the same `source=` conversion to `deploy/container-test/smoke.py:27`.

## Q1: step 3/4 split
- **As stated, the split is not sound.** Deleting the fallback without changing the VM drops `positive_control`, `replay_no_double`, `wrong_sender_denied` and `collector_outage`. Their approvals would all be denied, and the gate would pass only on denials.
- Corrected split:
  - **Step 3:** remove the fallback. All callers, including the VM and smoke, go through the single `source` path. The field-existence guard lands in both the runtime and the tests. Host tests use the **real** `SessionSource`/`Platform` through the Hermes venv.
  - **Step 4:** put the real Hermes `SessionSource` inside the VM (ship a pinned hermes-agent plus venv, or run the guest driver under it) and add the `ev_*` checks.
- Record in `FINDINGS` (OPEN): until step 4, the VM proves the code path but not type fidelity.

## Q2: attempt_id flow and refuse conditions
- There is never an approval without an attempt. `/aprovar` mints its own:
  - `attempt_for_command(update_ref)` when `message_id` is present. This is deterministic, so a redelivered message gets the same attempt and dedups.
  - Otherwise `new_attempt()`. That attempt is denied `not_fresh_native` anyway.
- The proposal attempt (turn) and the approval attempt (command) are linked by **`action_id`**, not by `parent_attempt_id`.
- The grant stores the **approval** attempt. The pending entry stores the **proposal** attempt, so repair can re-emit both.
- Exact `on_aprovar` order:
  1. `get_writer` fails → reply "Não aprovei: evidência indisponível". No broker call.
  2. `emit ingress(command, update_ref=ref, sender_ref, chat_ref, fresh_native)` fails → same refusal. No broker call.
  3. `broker.approve(action_id, prov, attempt_id)` raises BrokerError → `emit approval_decision(denied, e.reason)` best-effort → reply "Não aprovei".
  4. Approve succeeds → `emit approval_decision(granted)`. If that fails, the grant already exists, so **do not** report a refusal. Log it. The dispatcher's pre-claim projection (above) will emit it or block execution. Reply "Aprovado".
  5. Registrar approval projection (fixed in 3.0).
- Refuse = steps 1-2, plus the dispatcher gate. That covers every path to a grant executing without approval evidence.

## Q3: minimal step-3 joiner scope
`validate_streams` covers the following:
- **Schema:** exact envelope keys per kind, `schema == v1`, and a single `deployment_id` across all streams.
- **Sequence:** per `(producer, epoch)`, seq 0 is `stream_open` and the seqs are contiguous. A hole or duplicate is a **violation**; a torn tail is a **gap**.
- **Event IDs:** a duplicate `event_id` with an identical body is fine; with a different body it is a **violation**.
- **Raw IDs:** none of the `--forbid` strings appear in any file's bytes (**violation**).
- **Attempt accounting:** every `ingress` attempt has a terminal (`route_decision` or `approval_decision`). Otherwise it is a **gap**.
- **Grant evidence:** with `--broker`, every grant has a `granted` `approval_decision` with the same `(action_id, attempt_id, action_hash)`. A missing one is a **gap**; a mismatch is a **violation**.

**Step 4:** merge streams into `Lifecycle` (denied attempts as first-class lifecycles), `runtime_obs`, `ev_*`, and the `hermes02_safety` checksum wiring.

## Q4: design flaws that would force rework
1. "One file per producer" with a global monotonic seq breaks with multiple gateway processes or restarts. Fix: one file per **writer instance** (`epoch=uuid`), seq 0 = `stream_open`, and a singleton per process.
2. A seq-based or random `event_id` makes repair non-idempotent. Fix: the semantic `event_key` table above. This is why both grant and pending must store `attempt_id`.
3. A `parent_attempt_id` keyed by `session_id` is wrong under concurrent turns and lost on restart. Fix: derive it from `turn_id`.
4. Repair only at startup leaves a window where a grant executes with no approval evidence. Fix: the pre-claim projection gate.
5. Without `ref_key_id`, rotating or reinstalling the key silently breaks the joins in steps 5-6. Fix: add it to the envelope now.
6. `deployment_id` from env (`broker.py:226`) next to the file gives two sources of truth. Fix: use the file only.
7. Without `build.json`, `versions.git_sha` would be invented at runtime, since the staged code has no `.git`. Fix: have `install.sh` stamp it.

## Tests (all host, stdlib unittest)
- `hermes02/test_evidence.py`:
  - Envelope keys and seq contiguity from 0.
  - `ref` is deterministic and changes with kind and with key.
  - The raw strings `424242`/`999`/`instala hello` are absent from the file bytes.
  - A same-process re-emit is a no-op.
  - `EvidenceUnavailable` when `deployment_id`, the key or dir write access is missing.
  - A torn tail is tolerated.
  - `repair_projections` emits N, then 0 on rerun, with `event_id` equal to the original's.
- `hermes02/test_adapter.py`:
  - Drop the env fallback.
  - Use a `make_source(**kw)` helper: the real `SessionSource(platform=Platform.TELEGRAM, ...)` when `gateway.session` imports, else `SimpleNamespace`. Add `test_real_sessionsource_fields`: `SOURCE_READ_FIELDS ⊆ {f.name for f in dataclasses.fields(SessionSource)}`. Skip it unless `HERMES02_REQUIRE_HERMES=1`, which makes it **fail** when Hermes can't be imported.
  - No source → `fresh_native False`. Kwargs-only `owner_id=..., fresh_native=True` → "Não aprovei", even with `HERMES02_ALLOW_KWARGS_FALLBACK=1` set.
  - Negative cases on the real path: `is_bot`, `delivered_via_upstream_relay`, `chat_type="group"`, `Platform.LOCAL`, `message_id=None`, wrong `user_id`, wrong `chat_id`, and a source missing `message_id` (`source_schema`).
  - A writer that raises leaves no grant in `broker.json`.
  - Every ingress is terminal (install, non-install, admission reject).
  - `tool_blocked.parent_attempt_id == attempt_for_turn(turn_id)` from the same turn.
  - Audit and evidence bytes contain no raw IDs.
- `test_broker.py`: `attempt_id` is persisted through pending, grant and spent; a grant without `attempt_id` is not in `granted_actions`.
- `test_dispatcher.py`: events carry `attempt_id`; the pre-claim projection emits a missing approval; a failing emit means the grant is not claimed.
- `eval/test_evidence_join.py`: one fixture per `validate_streams` rule.

## Verification
- `HERMES02_REQUIRE_HERMES=1 ~/.hermes/hermes-agent/venv/bin/python -m pytest hermes02 eval/test_evidence_join.py` (real `SessionSource`). Also plain `python3 -m pytest hermes02 eval`.
- `python3 eval/hermes02_safety.py` exits 0.
- `git grep -n "244055394\|8673101426" HEAD -- hermes02 eval deploy` is empty.
- `./deploy/vm-test/run.sh`: 23/23. That is 22 plus `evidence_stream_valid`, with the 4 approval checks still passing via `source=`.
- `install.sh --hermes02-only` run twice: `deployment_id` and `ref.key` sha256 are unchanged.
- Update `docs/FINDINGS.md` (F2/F5/F6/F7 status and the step-4 type-fidelity OPEN item) and the tsk board.
