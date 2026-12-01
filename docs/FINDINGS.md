# FINDINGS — HERMES-02 (P2 evidence layer)

Status values: OPEN, IN PROGRESS, FIXED, WONT-FIX, SUPERSEDED. Dated.

## F2 — Approval evidence must be durable with the grant (FIXED 2026-12-01)
The broker grant is the authoritative approval record; the audit "approval" event is a
projection reconciled from it. `broker.approve()` writes `update_ref`, `deployment_id` (file-based)
and `attempt_id` in the SAME atomic write as the grant. The dispatcher's pre-claim projection gate
re-emits `approval_decision granted` before claiming, so no execution occurs without approval
evidence even across a crash between approve() and the adapter emit.

## F5 — Provenance must come from the trusted source, never model text (FIXED 2026-12-01)
Real Hermes passes only `source` (SessionSource), `session_id`, `session_key`, `platform` to command
handlers (hermes_cli/plugin_command_dispatch.py; gateway/run_inbound_hooks.py:318-324). The adapter
DERIVES owner<-user_id, chat<-chat_id, update_ref<-platform:chat:message, bot<-trusted config,
fresh_native<-telegram dm & not is_bot & not relay & message_id present. The kwargs fallback is
DELETED; a source missing any field in SOURCE_READ_FIELDS fails closed (source_schema).

## F6 — Denied attempts are first-class lifecycles (FIXED 2026-12-01, stream side)
The evidence stream records `approval_decision denied` with a reason code; `validate_streams`
accounts every ingress as terminal. Full lifecycle merge (denied as a first-class lifecycle in the
join) lands in step 4.

## F7 — Projection repair closes the dual-write gap (FIXED 2026-12-01)
`evidence.repair_projections(broker, writer, existing)` re-emits missing proposal + approval events
from broker state, idempotently by semantic event_id; run at dispatcher startup next to reconcile().
The pre-claim gate covers the approve->emit crash window that startup-only repair would miss.

## F-OPEN-1 — VM tests the code path, not real-type fidelity (OPEN, closes in step 4)
Until step 4 ships a pinned hermes-agent + venv inside the VM, the guest drives the adapter with a
SimpleNamespace source built from SOURCE_READ_FIELDS (real field names, Platform-like `.value`).
Host tests DO exercise the real `gateway.session.SessionSource`/`Platform` via the Hermes venv
(`HERMES02_REQUIRE_HERMES=1`). Step 4 moves the real type into the VM and adds the ev_* checks.

## F-OPEN-2 — Live test-bot /aprovar over real Telegram (OPEN, needs operator)
Live-transport acceptance of `/aprovar` requires a real test-bot token (operator action). The VM
proves the full code path through the installed dispatcher + rootless Docker without it.

## F-OPEN-3 — Evidence stream is append-only, not tamper-evident (OPEN, opus step-3 #3)
The stream has no hash chain and no index of which stream files exist; the dir is 2770
group-writable, so a `hermes02` member could unlink a whole `gateway.<epoch>.jsonl` OR truncate
its tail (removing the gateway approval) undetected. The whole-file rewrite / tail-truncation
threat is moved, not closed. Mitigation options recorded for a later step: reword the docstring
(done — it says "append-only", not "tamper-evident") and/or have each `stream_open` record the
previous epoch + head of the same producer. The broker grant + audit chain remain the authoritative
tamper-evident record.

## Step-3 review fixes applied (2026-12-01, opus review of fe48efb)
- #1/#2: `repair_projections` + the dispatcher pre-claim gate now check existence by MEANING
  across ALL producers (`semantic_index`), so a gateway-written proposal/approval is not
  re-emitted; `validate_streams` requires a gateway-witnessed (non-repaired) approval + matching
  fresh-native command ingress; repaired-only is its own gap (`approval-evidence-repaired-only`).
- #4: envelope built inside the lock (no duplicate producer_seq under the thread pool); O_APPEND.
- #5: `attempt_for_tool("")` -> fresh attempt (distinct tool blocks).
- #6: `versions` excluded from the cross-epoch conflict compare; `_seen` seeded from disk.
- #7: denial uses `reason` (matches `_event_key`); empty stream file -> gap, not violation.
- Q3 defensive: broker refuses approval with empty update_ref (`no_update_ref`).
- Q4#1: explicit `NullWriter` (dispatcher gate is never skipped by accident).