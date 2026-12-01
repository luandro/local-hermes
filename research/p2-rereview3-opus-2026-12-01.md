Warning: Code Mode (experimental) isn't available: claude -p and Agent SDK apps get it only when CLAUDE_CODE_EXPERIMENTAL_CODE_MODE is in the env block of --settings (the SDK's settings option). Starting with the ordinary tools.
**Verdict:** the provenance blocker is fixed, but this commit adds a new blocker in the join. The "a reject/reconcile only explains a spend if it comes after the claim" check never actually runs. Two other fixes are needed before step 3. I changed no code. I wrote the verdict to the plan file plan mode requires (`/home/luandro/.claude/plans/re-review-round-3-temporal-kahn-of-a3637fb3-d804-4083-bc7f-e386a4b77eed.md`).

## Q1: Does the provenance mapping now match real Hermes?
Mostly yes. I checked against `~/.hermes/hermes-agent` at commit 02f83f432d.
- **Fields:** `user_id`, `chat_id`, `chat_type`, `is_bot`, `message_id` and `profile` all exist on `SessionSource` (`gateway/session.py:72-91`).
- **Platform enum:** `Platform.TELEGRAM.value == "telegram"` (`gateway/config.py:239`), so `getattr(plat, "value", plat)` gives the right string.
- **Context passed to the handler:** `invoke_plugin_command` passes `source`, `session_id`, `session_key` and `platform` as you described (`gateway/run_inbound_hooks.py:317-320`).

Three problems remain:
- **HIGH — `hermes02/adapter.py:77`:** if `message_id` is None, `update_ref` becomes `"telegram:<chat>:None"`. That string is non-empty, so the evidence check at `broker.py:257` passes with no real message behind it. Fix: if `message_id` is None, set `fresh_native=False` and `update_ref=""`.
- **LOW — `adapter.py:75`:** `chat_type` defaults to `"dm"` when missing. The Telegram adapter also turns any unknown chat type into `"dm"` (`plugins/platforms/telegram/adapter.py:680`). Today the owner/chat equality check at `broker.py:201` is what actually saves you. Make the default fail closed.
- **LOW — tests:** they use plain strings, never the `Platform` enum, and the "cli" case doesn't match reality. The real CLI passes `source=None` (`hermes-agent/cli.py:1295`), so it lands on the kwargs fallback. That fallback is reachable in production. It's safe today because no Hermes surface passes `fresh_native`, but put it behind a test-only env flag.

## Q2: Can a local/CLI operator forge a Telegram DM source?
Not through the paths I traced.
- `execute_command` refuses unless `authorize_local_source(...) is True` (`gateway/session_commands.py:466-468`). That function returns None for any non-LOCAL source (`gateway/session_local.py:157-158`), which leads to `permission_denied`. So a local or app client can't run plugin commands on a Telegram session.
- The CLI either forwards through `slash.exec` on its own LOCAL session, or calls the handler with `source=None`.

The remaining forged-origin risk is the relay. Relay messages carry the underlying platform (`telegram`) with `delivered_via_upstream_relay=True` (`gateway/session.py:103-106`). Minimal guard: set `fresh_native=False` when that flag is set. Also add `str(chat_id) == str(user_id)` as a cheap second check that it's a private chat.

## Q3: Are the join fixes correct?
No — one is broken and two are incomplete.
1. **BLOCKER — `eval/evidence_join.py:75` and `:115-117`:** the join only keeps each event's body. The registrar stores `seq` on the outer event, not in the body (`hermes02/registrar.py:130`). So every `seq` reads as 0 and `0 > 0` is never true. Result: once a claim exists, nothing can ever "explain" the spend. The test fixture puts `seq` on the outer event too (`eval/test_evidence_join.py:32`). `test_spent_not_executed_held_is_gap` (`:88-94`) still passes because it checks only `lifecycle`. The gap it actually produces is `unfinished-claim`, not `spent-not-executed`. Fix: copy the outer `seq` into each body. Add a test where a reject comes before the claim, and assert on `gaps`.
2. **MED — outcomes without the matching earlier events:**
   - An `outcome` with no spend isn't flagged, because only a claim triggers the check (`:119-121`).
   - A `failed` outcome with no claim is accepted as a clean failure (`:140-141`). The dispatcher creates exactly this case itself: it logs `failed` from the hash self-check before it writes the claim (`dispatcher.py:63-66`). Fix: write the claim before the self-check, then make "outcome without claim" a violation.
3. **LOW — `:128-137`:** a success outcome or a container alongside a `not_run` outcome is not flagged as a contradiction, because `multiple-outcomes` only counts success and failed outcomes.

**Can `evidence_join_clean` pass while a real violation exists?** Yes:
- `guest-test.sh:430-431` throws away docker's errors and doesn't check its return code. If `docker ps -a` fails, the list is `[]`, which the join reads as "observed zero containers". A crash-window spend then becomes a gap instead of failing. Pass `None` when the command fails.
- An audit file rewritten as a whole, including its `head`, still passes the chain check. Step 3's HMAC'd private stream is what closes that.
- Only `rt_act_*` containers are checked, so a container started by some other route is invisible to the join.

The not_run path in the dispatcher is correct (`dispatcher.py:76-83`, `:135`).

## Q4: Is step 3 next?
Yes, with the scope you listed, but fix the `seq` bug, the `update_ref` issue and the docker return code first. For the VM, inject a stub `SessionSource` rather than installing the hermes package. It should use the real field names and the `Platform` enum, with `message_id` set, and go through `hermes_cli.plugin_command_dispatch.invoke_plugin_command`. Once that works, retire the kwargs fallback.
