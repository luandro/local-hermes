#!/usr/bin/env python3
"""HERMES-02 evidence join (P2 step 2) — classify every action lifecycle and flag violations.

Reads the durable broker store (authoritative approval/spend record) and the append-only audit
log (a reconciled PROJECTION of broker state) and, optionally, an observed runtime container list.
Joins by action_id; verifies the action_hash agrees across broker records and (non-reject) audit
events; recomputes the audit hash chain.

Pure stdlib, read-only. No Telegram / Docker / model. Deterministic. Usable inside every P0 case
and as a CI gate: exit nonzero on any violation.

Lifecycle per action_id:
  proposed-not-approved : pending, no grant
  approved-not-executed : grant, not spent (still valid or expired)
  executed              : spent AND a claim event exists (owner-approved, claimed, ran)
  spent-not-executed    : spent but explained by a reject/reconcile event, no claim (GAP, not run)
  denied                : a reject event, no pending/grant/spent

Violations (fail):
  broker-hash-inconsistent  : pending/grant/spent hashes disagree with each other
  hash-mismatch             : a non-reject audit hash differs from the broker hash
  execution-without-grant   : spent but never granted
  spend-without-claim-event : spent, has a container or terminal outcome, but no claim event
  claim-without-proposal    : claim/outcome event for an action the broker never proposed
  grant-without-pending     : grant with no pending record
  multiple-outcomes         : >1 terminal (success/failed) outcome
  unexplained-container     : an observed rt_act_* container no executed lifecycle explains
  missing-container         : an executed action whose container is absent (only with --containers)
  audit-chain-broken        : the audit hash chain does not recompute

Gaps (reported, not fatal — broker is authoritative, audit is a projection):
  missing-audit-proposal / missing-audit-approval : broker has it, audit projection missing
  spent-not-executed    : a spend explained by reject/reconcile with no claim (never ran)
  unfinished-claim      : a claim with no terminal outcome (reconcile pending)

Run: python3 eval/evidence_join.py --broker PATH --audit PATH [--containers NAME ...]
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

SCHEMA = "hermes02_evidence_join.v1"
_GENESIS = "0" * 64


def _load(path: Path) -> dict:
    return json.loads(Path(path).read_text())


def _chain_ok(audit: dict) -> bool:
    prev = _GENESIS
    for e in audit.get("events", []):
        body = {**e["body"], "prev": prev}
        chain = hashlib.sha256(json.dumps(body, sort_keys=True,
                                          separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
        if chain != e.get("chain"):
            return False
        prev = chain
    return prev == audit.get("head")


def join(broker: dict, audit: dict, containers: list[str] | None = None) -> dict:
    have_containers = containers is not None  # [] means "observed zero", not "not provided"
    containers = containers or []
    pending = broker.get("pending", {})
    grants = broker.get("grants", {})
    spent = broker.get("spent", {})
    events = audit.get("events", [])

    by_action: dict[str, list[dict]] = {}
    for e in events:
        # copy the OUTER seq into the body (registrar stores seq on the event, not the body);
        # the "explained after claim" ordering depends on it (opus r3 blocker).
        b = {**e["body"], "seq": e.get("seq", 0)}
        by_action.setdefault(b["action_id"], []).append(b)

    violations: list[str] = []
    if not _chain_ok(audit):
        violations.append("audit:audit-chain-broken")

    actions: list[dict] = []
    all_ids = set(pending) | set(grants) | set(spent) | set(by_action)
    executed_ids: set[str] = set()

    for aid in sorted(all_ids):
        p = pending.get(aid)
        g = grants.get(aid)
        s = spent.get(aid)
        ev = by_action.get(aid, [])
        kinds = [e["kind"] for e in ev]
        v: list[str] = []
        gap: list[str] = []

        # broker hash consistency (pending/grant/spent must agree)
        broker_hashes = {x["frozen"]["action_hash"] for x in (p,) if x} | \
                        {g["action_hash"] for _ in (g,) if _} | \
                        {s["action_hash"] for _ in (s,) if _}
        broker_hashes.discard(None)
        if len(broker_hashes) > 1:
            v.append("broker-hash-inconsistent")
        broker_hash = next(iter(broker_hashes)) if len(broker_hashes) == 1 else None

        # audit hashes EXCLUDING reject events (a reject logs the caller-supplied hash)
        audit_hashes = {e["action_hash"] for e in ev if e["kind"] != "reject" and e.get("action_hash")}
        if broker_hash and (audit_hashes - {broker_hash}):
            v.append("hash-mismatch")

        has_claim = "claim" in kinds
        terminal = [e for e in ev if e["kind"] == "outcome"
                    and e["detail"].get("status") in ("success", "failed", "not_run")]
        success = any(e["detail"].get("status") == "success" for e in terminal)
        failed = any(e["detail"].get("status") == "failed" for e in terminal)
        not_run = any(e["detail"].get("status") == "not_run" for e in terminal)
        # a reject/reconcile only "explains" a no-claim spend if it is a reconcile (crash between
        # spend and claim). A reject proves nothing about whether it ran. With a claim, the held
        # path writes a terminal not_run, so no explanation is needed (opus r4 MED-2).
        claim_seq = next((e.get("seq", 0) for e in ev if e["kind"] == "claim"), None)
        explained = (claim_seq is None and any(e["kind"] == "reconcile" for e in ev))

        # claim/outcome with NO broker spend -> broker state lost (e.g. restored from backup)
        if not s and has_claim:
            v.append("claim-without-spend")
        # an outcome with no claim -> the claim event is missing (invariant broken)
        if "outcome" in kinds and not has_claim:
            v.append("outcome-without-claim")
        # not_run contradicted by a success/failed outcome or an observed container
        if not_run and (success or failed or (have_containers and ("rt_" + aid) in containers)):
            v.append("contradictory-outcome")

        if s:
            if not g:
                v.append("execution-without-grant")
            # "ran" = a success outcome OR an observed container. A `failed` outcome always has a
            # claim (the dispatcher writes the claim before executing), so failed-no-claim is a
            # violation (outcome-without-claim above), not a clean lifecycle.
            ran = success or (have_containers and ("rt_" + aid) in containers)
            if ran:
                if not has_claim:
                    v.append("spend-without-claim-event")
                lifecycle = "executed"
                executed_ids.add(aid)
                if not terminal:
                    gap.append("unfinished-claim")   # container exists, outcome not yet recorded
                if sum(1 for e in terminal if e["detail"].get("status") in ("success", "failed")) > 1:
                    v.append("multiple-outcomes")
            elif not_run:
                lifecycle = "spent-not-executed"     # held before run (terminal not_run)
            elif failed:
                lifecycle = "failed"                 # claimed, ran, failed cleanly, no container
            else:
                lifecycle = "spent-not-executed"
                if explained:
                    gap.append("spent-not-executed")  # held/reconciled after the claim, never ran
                elif not has_claim:
                    if have_containers:
                        gap.append("spent-not-executed")  # crash window, no container observed
                    else:
                        v.append("spend-without-claim-event")  # fail closed (containers unknown)
                else:
                    gap.append("unfinished-claim")    # claimed, no outcome yet (reconcile pending)
        elif g:
            if not p:
                v.append("grant-without-pending")
            lifecycle = "approved-not-executed"
        elif p:
            lifecycle = "proposed-not-approved"
        elif "reject" in kinds:
            lifecycle = "denied"
        else:
            lifecycle = "unknown"

        if p and "proposal" not in kinds:
            gap.append("missing-audit-proposal")
        if g and "approval" not in kinds:
            gap.append("missing-audit-approval")
        if not p and ("claim" in kinds or "outcome" in kinds):
            v.append("claim-without-proposal")

        if v:
            violations.extend(f"{aid}:{x}" for x in v)
        actions.append({"action_id": aid, "lifecycle": lifecycle, "violations": v, "gaps": gap})

    # container reconciliation (only rt_act_* names are action containers)
    if have_containers:
        rt_names = [n for n in containers if n.startswith("rt_act_")]
        for name in rt_names:
            rt = name[3:]
            if rt not in executed_ids:
                violations.append(f"{name}:unexplained-container")
        for aid in executed_ids:
            if ("rt_" + aid) not in containers:
                violations.append(f"{aid}:missing-container")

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


def validate_streams(dir: Path, broker: dict | None = None, forbidden=()) -> dict:
    """Step-3 minimal joiner: validate the private evidence streams (opus Q3).

    Checks: schema + single deployment_id; per (producer,epoch) seq 0 == stream_open and
    contiguous (hole/dup -> violation, torn tail -> gap); duplicate event_id with different
    body -> violation; forbidden raw strings in the bytes -> violation; every ingress has a
    terminal (route_decision|approval_decision) -> gap; with broker, every grant has a
    granted approval_decision with same (action_id,attempt_id,action_hash) -> gap/mismatch.
    """
    from hermes02.evidence import load_streams  # local import; keeps join() import-light
    violations: list[str] = []
    gaps: list[str] = []
    dir = Path(dir)
    if not dir.exists():
        return {"violations": [f"evidence-dir-missing:{dir}"], "gaps": []}
    # forbidden raw strings anywhere in the bytes (step 3: no raw ids / text on disk)
    for p in sorted(dir.glob("*.jsonl")):
        try:
            blob = p.read_text()
        except OSError:
            violations.append(f"torn-read:{p.name}")
            continue
        for s in forbidden:
            if s and s in blob:
                violations.append(f"raw-id-in-evidence:{p.name}:{s}")
    streams = load_streams(dir)
    dids: set[str] = set()
    by_stream: dict[str, list[dict]] = {}
    event_bodies: dict[str, dict] = {}
    ingress_attempts: set[str] = set()
    terminal_attempts: set[str] = set()
    gw_ingress: dict[str, dict] = {}
    cmd_ingress: dict[str, dict] = {}   # by attempt_id (opus Q3#1)
    grant_evidence: dict[str, list[dict]] = {}
    for s in streams:
        recs = s["records"]
        if s["torn_tail"]:
            gaps.append(f"torn-tail:{Path(s['path']).name}")
        if not recs:
            # an empty stream file (init write failure) is a GAP, not a violation (opus #6)
            gaps.append(f"empty-stream:{Path(s['path']).name}")
            continue
        key = (recs[0].get("producer"), recs[0].get("stream_epoch"))
        by_stream.setdefault(key, []).extend(recs)
        for r in recs:
            dids.add(r.get("deployment_id"))
            if r.get("kind") == "ingress":
                ingress_attempts.add(r.get("attempt_id"))
                # index by attempt_id (NOT action_id): a second /aprovar with a new message id
                # gets a new attempt; check the GRANT's own attempt, not the last one (opus Q3#1).
                if r.get("ingress_type") == "command":
                    # keep a gateway, non-repaired, fresh-native ingress per attempt; a later
                    # redelivery with fresh_native=False must NOT clobber it (opus nit 1).
                    prev = cmd_ingress.get(r.get("attempt_id"))
                    if prev is None or (r.get("producer") == "gateway"
                                        and not r.get("repaired")
                                        and r.get("fresh_native") is True):
                        cmd_ingress[r.get("attempt_id")] = r
            if r.get("kind") in ("route_decision", "approval_decision"):
                terminal_attempts.add(r.get("attempt_id"))
            if r.get("kind") == "approval_decision" and r.get("decision") == "granted":
                grant_evidence.setdefault(r.get("action_id"), []).append(r)
            eid = r.get("event_id")
            if eid:
                # compare SEMANTIC content only; observed_at/producer_seq/stream_epoch/versions
                # legitimately differ between a re-emit and the original (idempotent repair,
                # redeploy restamp — opus #6).
                vol = ("producer_seq", "observed_at", "stream_epoch", "versions")
                body = {k: v for k, v in r.items() if k not in vol}
                if eid in event_bodies and event_bodies[eid] != body:
                    violations.append(f"conflicting-event-id:{eid}")
                event_bodies[eid] = body
    if len(dids) > 1:
        violations.append(f"multiple-deployment-ids:{sorted(d for d in dids if d)}")
    # per-stream seq contiguity from 0 with stream_open at 0
    for (producer, epoch), recs in by_stream.items():
        seqs = [r.get("producer_seq") for r in recs]
        if not recs or recs[0].get("kind") != "stream_open" or recs[0].get("producer_seq") != 0:
            violations.append(f"no-stream-open:{producer}:{epoch}")
        if seqs != list(range(len(seqs))):
            violations.append(f"seq-not-contiguous:{producer}:{epoch}")
    # attempt accounting: every ingress is terminal
    for a in sorted(ingress_attempts):
        if a and a not in terminal_attempts:
            gaps.append(f"ingress-not-terminal:{a}")
    # grant evidence: every grant must have a GATEWAY-witnessed (non-repaired) granted
    # approval_decision + a matching fresh-native command ingress at the GRANT's own attempt
    # (opus #1, Q3#1). A repaired-only record is a gap (a failure in a fresh VM run).
    if broker is not None:
        for action_id, g in broker.get("grants", {}).items():
            # deployment_id cross-check runs for EVERY grant, even repaired-only (opus nit).
            gd = g.get("deployment_id")
            if not gd:
                violations.append(f"grant-empty-deployment-id:{action_id}")
            # empty attempt_id is a violation (like empty deployment_id) — opus nit 2.
            if not g.get("attempt_id"):
                violations.append(f"grant-empty-attempt-id:{action_id}")
            recs = grant_evidence.get(action_id, [])
            gw = [r for r in recs if r.get("producer") == "gateway" and not r.get("repaired")]
            if not gw:
                if recs:
                    gaps.append(f"approval-evidence-repaired-only:{action_id}")
                else:
                    gaps.append(f"grant-without-approval-evidence:{action_id}")
                continue
            mismatch = False
            for r in gw:
                if r.get("attempt_id") != g.get("attempt_id") or \
                   r.get("action_hash") != g.get("action_hash"):
                    mismatch = True
            if mismatch:
                violations.append(f"grant-evidence-mismatch:{action_id}")
            # the grant's OWN attempt must have a fresh-native command ingress for this action
            ing = cmd_ingress.get(g.get("attempt_id"))
            if not ing or ing.get("action_id") != action_id or ing.get("fresh_native") is not True:
                gaps.append(f"grant-without-ingress:{action_id}")
            if gd:
                sd = {r.get("deployment_id") for r in recs if r.get("deployment_id")}
                if sd and gd not in sd:
                    violations.append(f"grant-deployment-id-mismatch:{action_id}")
    return {"violations": violations, "gaps": gaps}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--broker", required=True)
    ap.add_argument("--audit", required=True)
    ap.add_argument("--containers", nargs="*", default=None)
    ap.add_argument("--evidence", default=None, help="evidence dir -> validate_streams")
    ap.add_argument("--forbid", nargs="*", default=[], help="raw strings that must not appear")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    res = join(_load(Path(a.broker)), _load(Path(a.audit)), a.containers)
    if a.evidence:
        vs = validate_streams(Path(a.evidence), broker=_load(Path(a.broker)),
                              forbidden=a.forbid)
        res["evidence_streams"] = vs
        if vs["violations"]:
            res["gate"]["shippable"] = False
            res["gate"]["deterministic"] = False
            res["gate"]["reasons"] = res["gate"].get("reasons", []) + \
                [f"evidence:{v}" for v in vs["violations"]]
    txt = json.dumps(res, indent=2, ensure_ascii=False)
    if a.out:
        Path(a.out).write_text(txt)
    print(json.dumps(res["gate"], indent=2))
    return 0 if res["gate"]["shippable"] else 1


if __name__ == "__main__":
    raise SystemExit(main())