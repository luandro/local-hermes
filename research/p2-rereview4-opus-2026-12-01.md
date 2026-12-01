Warning: Code Mode (experimental) isn't available: claude -p and Agent SDK apps get it only when CLAUDE_CODE_EXPERIMENTAL_CODE_MODE is in the env block of --settings (the SDK's settings option). Starting with the ordinary tools.
**Verdict: no blockers in fd9a19e.** The r3 seq blocker and the HIGH message_id item are fixed. Two MED items and a few LOW ones remain. I only read code; nothing was changed. The full write-up with file:line citations is in the plan file.

## Q1 — Are the fixes correct?

- **seq: fixed.** `eval/evidence_join.py:77` copies the outer seq that `hermes02/registrar.py:130` writes, so the claim ordering now works.
  - **LOW:** that `seq` is outside the hash-chained body (`registrar.py:124-127`), so editing it doesn't break the chain. The damage is limited: it can only switch an action between two gap labels, never turn a violation into a pass, because seq is ignored when there is no claim. Fix: use the list position from `enumerate(events)`, which the chain does protect, and make sure step 3's HMAC covers it.
- **message_id: fixed** (`hermes02/adapter.py:74,82-83`). The real Telegram adapter always sets it (`telegram/adapter.py:6423-6426`).
- **outcome-without-claim: fixed** (`evidence_join.py:126`). With the claim now written first (`hermes02/dispatcher.py:65-74`), every outcome path has a claim.
- **Contradiction check: fixed** (`evidence_join.py:129-130`).
- **MED-1: the docker fix is not fail-closed.** In `guest-test.sh:431-434`, a failed `docker ps` gives `containers=None`. That switches off the `unexplained-container` and `missing-container` checks (`evidence_join.py:186`), and `evidence_join_clean` still passes. Docker must work in the VM, so a nonzero return code there should fail the case.
- **MED-2: `explained` is too broad** (`evidence_join.py:119-120`). Any reject or reconcile counts as an explanation.
  - With no claim and no container list, a replay `reject:already_spent` turns the fail-closed `spend-without-claim-event` violation into a gap. A replay proves nothing about whether the action ran.
  - With a claim, a reconcile `indeterminate-hold` gets labelled "never ran", even though reconcile wrote it because the outcome is unknown.
  - Fix: without a claim, only a `reconcile` event should explain a spend. With a claim, drop `explained`; the held path already writes a terminal `not_run` (`dispatcher.py:81-82`).
- **Other ways the join passes with a real problem:**
  - the whole-file rewrite, which step 3 closes;
  - MED-1;
  - the seq relabel, which only changes a gap label;
  - audit `approval` events are never cross-checked against the grant's owner (LOW).

## Q2 — Is the configured-owner check enough?

**Yes, if you add one startup check.** `hermes02/broker.py:201` requires the chat id and the user id to match the configured `CHAT_ID` and `OWNER_ID`. So `chat_id == user_id` holds on every request exactly when `CHAT_ID == OWNER_ID`, and a per-request check adds nothing. Assert `CHAT_ID == OWNER_ID` once at broker/adapter init and in `run_dispatcher.py:59-60`. A misconfigured group chat id then refuses to start.

This matters because `chat_type == "dm"` is weaker than it looks:
- `SessionSource.chat_type` defaults to `"dm"` in `gateway/session.py`.
- Telegram's `_gateway_chat_type` maps any unknown chat type to `"dm"` (`telegram/adapter.py:677-680`).
- So the fail-closed default at `adapter.py:79` never fires on a real source. The configured owner-DM id is the real guard.

Two other points:
- **Relay flag:** Hermes doesn't send it over the wire, so a peer can't fake it. Rejecting on it is right.
- **Edits:** an edited `/aprovar` goes to platform events, not to commands (`telegram/adapter.py:2590-2607`), so it can't approve again.

## Q3 — Step 3 plan: sound, with three corrections

1. **Use the real `gateway.session.SessionSource` and `Platform.TELEGRAM` from the installed Hermes, not a stub.** A stub only repeats your own assumptions about field names. Call it the way the gateway does (`gateway/run_inbound_hooks.py:319-321`): `source=`, `session_id=`, `session_key=`, `platform=src.platform.value`. Better still, build the source through `TelegramAdapter._build_message_event` from a fake message.
2. **Add negative cases on the real path:**
   - a group chat;
   - a non-owner user in the owner chat;
   - `is_bot=True`;
   - `message_id=None`;
   - the relay flag set;
   - the CLI path, which passes `source=None, platform="cli"` (`cli.py:1295-1297`).
3. **Delete the fallback outright** (`adapter.py:90-105`) instead of keeping the env flag.
   - `hermes02/test_adapter.py:18` sets `HERMES02_ALLOW_KWARGS_FALLBACK` in `setUp` and never unsets it, so it leaks into later tests in the same run.
   - Add a test that a call without `source` gets `fresh_native=False`.
   - Add a check that every `SessionSource` field the adapter reads still exists, so a Hermes upgrade fails loudly.
