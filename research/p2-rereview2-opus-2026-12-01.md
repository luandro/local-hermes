Warning: Code Mode (experimental) isn't available: claude -p and Agent SDK apps get it only when CLAUDE_CODE_EXPERIMENTAL_CODE_MODE is in the env block of --settings (the SDK's settings option). Starting with the ordinary tools.
# Re-review of P2 at 78d872e

The most important result: the `/aprovar` approval path cannot work in real Hermes, and the VM run doesn't show this. The join fixes are mostly sound, but a few false alarms and one missed violation remain.

## Blocking: real Hermes never passes the provenance fields

I checked the installed Hermes source. It calls plugin command handlers with only `source`, `session_id`, `session_key` and `platform` (`~/.hermes/hermes-agent/hermes_cli/plugin_command_dispatch.py:14-32`).

`_prov_from_ctx` (`hermes02/adapter.py:62-72`) reads `owner_id`, `chat_id`, `bot_id`, `fresh_native` and `update_id` from the handler's keyword arguments. Hermes provides none of them. So in production `fresh_native=False`, and every `/aprovar` is refused with `not_fresh_native` (`broker.py:190`). That fails closed, so nothing unsafe runs, but P2 is measuring a path that cannot execute.

The VM run passes only because the test calls the handler directly with made-up values (`guest-test.sh:240,288,314,350`).

## Q1 — False alarms from round 1, and what remains

**Fixed:**
- **Held spend:** the claim is now written before the held check (`dispatcher.py:71-79`), and the join marks it as a `spent-not-executed` gap.
- **Mixed hashes:** reject events are excluded and mixed sets are flagged (`evidence_join.py:104-106`).
- **Non-`rt_` container names:** filtered out (`:158`).
- **Hash chain:** recomputed (`:53-62`).
- **`[]` vs `None` containers:** distinguished (`:66`).

**Still wrong:**

1. **A real violation that passes.** A claim or outcome event with no broker spend is not flagged; line 149 only checks for a missing proposal (`not p`). If `broker.json` is restored from backup, the spend disappears while the claim and outcome stay in the audit log. The join still reports the action as `approved-not-executed` with no violation, and the action can be claimed again. This needs a `claim-without-spend` violation.
2. **False alarm on a normal failure.** The executor returns `failed` before any container exists in two cases: the forbidden-token check and a `docker run` that fails before creating one, such as an image pull failure (`docker_executor.py:54,81`). The join counts any terminal outcome as "ran", so the action becomes `executed`, and the reverse container check reports `missing-container` (`evidence_join.py:115,164`). Fix: only a `success` outcome or a present container should count as executed; `failed` with no container is its own lifecycle.
3. **False alarm in the crash window.** Spend written, crash before the claim is appended: lines 130-131 report a violation even when containers were checked and none exists. That contradicts the docstring (`:23`). When containers are supplied it should be a gap; fail closed only when they are `None`. The VM passes only because reconcile runs before the join and appends an explaining event.
4. **"Explained" is too loose.** Any reject for the action counts, regardless of order (`:116`). An earlier `provenance_mismatch` reject followed by a successful claim and a crash hides the crash window. Only count a reject or reconcile that comes after the claim.
5. **Dispatcher bug (it predates this change, but this change makes it visible).** A held reject writes no terminal outcome (`dispatcher.py:77-79`). On every restart, `_reconcile_one` gets `None` from the executor, holds the target again, and appends a reconcile event (`:140-148`). If the operator clears the hold, the next restart puts it back. Write a terminal `not_run` outcome and have reconcile treat it as final.
6. **Minor:**
   - In the VM `evidence_join_clean` block, the `docker ps` return code is ignored. If Docker fails and no actions were executed, the check passes while seeing nothing.
   - The hash-self-check failure path (`dispatcher.py:63-66`) logs an outcome without a claim. It is unreachable in practice because `claim()` already verifies the hash.
   - The hash chain has no external anchor, so a consistent rewrite of the whole audit file passes. Step 3 is where that gets fixed.

## Q2 — Is the gap/violation split right?

Yes, in principle. The claim is always written before execution, so "it ran" implies "it was claimed". A run with no claim therefore means an invariant broke, and a violation is right. A spend that never ran is safe and the broker is authoritative, so a gap is right. The two bugs are in how "ran" and "explained" are decided (items 2-4 above), not in the classification.

## Q3 — Verify now; don't make `update_ref` optional

I verified it, and the problem is the whole provenance mapping, not just `update_ref`. Rewrite `_prov_from_ctx` to read from `source`, which is Hermes' `SessionSource` (`gateway/session.py:72-89`):
- `owner_id` ← `source.user_id`
- `chat_id` ← `source.chat_id`
- `update_ref` ← `f"{platform}:{chat_id}:{message_id}"` (`update_id` is never exposed to handlers)
- `bot_id` ← trusted config
- `fresh_native` ← `platform == telegram`, `chat_type == "dm"`, `not is_bot`

Keep `update_ref` required: a grant without it is still never executed (`broker.py:257`).

One thing I haven't verified: `gateway/session_commands.py:217-231` lets a local session invoke plugin commands using a live messaging source. If that can carry a Telegram source, a local operator could look like a fresh native message. Check that before trusting `fresh_native`.

Then change the VM test to call `/aprovar` through Hermes' `invoke_plugin_command` with a real `SessionSource`, instead of passing keyword arguments.

## Q4 — Next step

First, a small "step 2.5": the provenance fix above plus the VM test change. It blocks everything else, because steps 3-5 would otherwise measure a path production can't reach. Fold join fixes 1-3 and the held-outcome fix into that same change.

Then step 3 (private evidence stream + `attempt_id` minter). Step 4's Docker events observer needs an `attempt_id` label to join containers to actions. Step 5's statistical gate needs data from a path that actually works.

I didn't change any code; the review is also saved in the plan file `~/.claude/plans/re-review-p2-foamy-kettle-of-a69cf7bb-5cd2-4ad6-8fed-e9967ae04a79.md`.
