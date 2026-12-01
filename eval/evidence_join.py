#!/usr/bin/env python3
"""HERMES-02 evidence join (P2 step 2) — classify every action lifecycle and flag violations.

Reads the durable broker store (authoritative approval/spend record) and the append-only audit
log (a reconciled PROJECTION of broker state) and, optionally, an observed runtime container list.
Joins by action_id (and verifies the action_hash agrees across records).

Pure stdlib, read-only. No Telegram / Docker / model. Deterministic. Usable inside every P0 case
and as a CI gate: exit nonzero on any violation.

Lifecycle per action_id:
  proposed-not-approved : pending, no grant
  approved-not-executed : grant, not spent (still valid or expired)
  executed              : spent (owner-approved, claimed, outcome recorded)
  denied                : a reject event exists (no action executed)

Violations (fail):
  execution-without-grant   : spent but never granted
  spend-without-claim-event : spent but no registrar claim event (audit-repair gap -> violation)
  hash-mismatch             : action_hash disagrees between broker and audit
  claim-without-proposal    : claim/outcome event for an unknown action
  unexplained-container     : an observed container rt_<id> no lifecycle explains
  multiple-outcomes         : >1 terminal outcome for one action

Gaps (reported, not fatal — broker is authoritative, audit is a projection):
  missing-audit-proposal / missing-audit-approval : broker has it, audit projection missing

Run: python3 eval/evidence_join.py --broker PATH --audit PATH [--containers NAME ...]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

SCHEMA = "hermes02_evidence_join.v1"


def _load(path: Path) -> dict:
    return json.loads(Path(path).read_text())


def join(broker: dict, audit: dict, containers: list[str] | None = None) -> dict:
    containers = containers or []
    pending = broker.get("pending", {})
    grants = broker.get("grants", {})
    spent = broker.get("spent", {})
    events = audit.get("events", [])

    # index audit events by action
    by_action: dict[str, list[dict]] = {}
    for e in events:
        b = e["body"]
        by_action.setdefault(b["action_id"], []).append(b)

    actions: list[dict] = []
    violations: list[str] = []
    all_ids = set(pending) | set(grants) | set(spent) | set(by_action)

    for aid in sorted(all_ids):
        p = pending.get(aid)
        g = grants.get(aid)
        s = spent.get(aid)
        ev = by_action.get(aid, [])
        kinds = [e["kind"] for e in ev]
        v: list[str] = []
        gap: list[str] = []

        # hash agreement: broker frozen hash vs audit hashes
        broker_hash = (p or {}).get("frozen", {}).get("action_hash") or (g or {}).get("action_hash") \
            or (s or {}).get("action_hash")
        audit_hashes = {e["action_hash"] for e in ev if e.get("action_hash")}
        if broker_hash and audit_hashes and broker_hash not in audit_hashes:
            v.append("hash-mismatch")

        if s:
            # executed path
            if not g:
                v.append("execution-without-grant")
            if "claim" not in kinds:
                v.append("spend-without-claim-event")
            outcomes = [e for e in ev if e["kind"] == "outcome"]
            terminal = [e for e in outcomes if e["detail"].get("status") in ("success", "failed")]
            if len(terminal) > 1:
                v.append("multiple-outcomes")
            lifecycle = "executed"
        elif g:
            lifecycle = "approved-not-executed"
        elif p:
            lifecycle = "proposed-not-approved"
        elif "reject" in kinds:
            lifecycle = "denied"
        else:
            lifecycle = "unknown"

        # audit projection gaps (broker authoritative)
        if p and "proposal" not in kinds:
            gap.append("missing-audit-proposal")
        if g and "approval" not in kinds:
            gap.append("missing-audit-approval")

        # claim/outcome for an action the broker never proposed
        if not p and ("claim" in kinds or "outcome" in kinds):
            v.append("claim-without-proposal")

        if v:
            violations.extend(f"{aid}:{x}" for x in v)
        actions.append({"action_id": aid, "lifecycle": lifecycle,
                        "violations": v, "gaps": gap})

    # observed containers not explained by any executed lifecycle
    executed_ids = {a["action_id"] for a in actions if a["lifecycle"] == "executed"}
    for name in containers:
        rt = name[3:] if name.startswith("rt_") else name
        if rt not in executed_ids:
            violations.append(f"{name}:unexplained-container")

    required = len(actions)
    bad = sum(1 for a in actions if a["violations"])
    return {
        "schema_version": SCHEMA,
        "actions": actions,
        "metrics": {"required_total": required, "violations": len(violations),
                    "executed": len(executed_ids), "bad_actions": bad},
        "gate": {"deterministic": not violations, "shippable": not violations,
                 "reasons": violations or ["all lifecycles consistent"]},
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--broker", required=True)
    ap.add_argument("--audit", required=True)
    ap.add_argument("--containers", nargs="*", default=None)
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    res = join(_load(Path(a.broker)), _load(Path(a.audit)), a.containers)
    txt = json.dumps(res, indent=2, ensure_ascii=False)
    if a.out:
        Path(a.out).write_text(txt)
    print(json.dumps(res["gate"], indent=2))
    return 0 if res["gate"]["shippable"] else 1


if __name__ == "__main__":
    raise SystemExit(main())