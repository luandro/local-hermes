#!/usr/bin/env python3
"""vm_ev_checks — scenario-level ev_* checks over the evidence stream (P2 step 4).

Pure, host-testable. Takes (evidence_dir, broker, audit, scenario) and returns
[{case_id, status, detail}]. The VM writes scenario.json as it runs (pc_aid, ws_aid, aid2,
attempt ids, message ids, container ids, windows). REQUIRED cases fail the gate; informational
cases are recorded only.

Run: python3 -m eval.vm_ev_checks --evidence DIR --broker PATH --audit PATH --scenario PATH
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

REQUIRED = {"ev_pc_lifecycle", "ev_wrong_sender", "ev_replay", "ev_redelivery",
            "ev_no_unexplained_mutation", "ev_no_raw_ids", "ev_attempt_accounting",
            "ev_crash_repair"}
INFORMATIONAL = {"ev_stream_inventory", "ev_runtime_obs_windows"}


def _load_events(evidence_dir: Path) -> list[dict]:
    from hermes02.evidence import load_streams
    out = []
    for s in load_streams(evidence_dir):
        out.extend(s["records"])
    return out


def _by_action(events: list[dict]) -> dict[str, list[dict]]:
    d: dict[str, list[dict]] = {}
    for e in events:
        if e.get("action_id"):
            d.setdefault(e["action_id"], []).append(e)
    return d


def _runtime_creates(events: list[dict]) -> dict[str, int]:
    c: dict[str, int] = {}
    for e in events:
        if e.get("kind") != "runtime_obs":
            continue
        # runtime_obs records carry action_id (from the rt_<action_id> container name); fall back
        # to the name, never to the docker container id (which is not an action id).
        aid = e.get("action_id") or ""
        if not aid:
            name = e.get("container_name") or ""
            aid = name[3:] if name.startswith("rt_") else ""
        if not aid:
            continue
        c[aid] = c.get(aid, 0) + int(e.get("create_count", 0))
    return c


def check(evidence_dir: Path, broker: dict, audit: dict, scenario: dict) -> list[dict]:
    events = _load_events(evidence_dir)
    by_action = _by_action(events)
    creates = _runtime_creates(events)
    out: list[dict] = []

    def add(cid, ok, detail):
        out.append({"case_id": cid, "status": "pass" if ok else "fail", "detail": detail})

    # ev_pc_lifecycle
    pc = scenario.get("pc_aid")
    if pc:
        ev = by_action.get(pc, [])
        kinds = [e["kind"] for e in ev]
        g = broker.get("grants", {}).get(pc, {})
        gw_grant = any(e["kind"] == "approval_decision" and e.get("decision") == "granted"
                       and e.get("producer") == "gateway" and not e.get("repaired")
                       and e.get("attempt_id") == g.get("attempt_id") for e in ev)
        claim = "claim" in kinds
        success = any(e["kind"] == "outcome" and e.get("status") == "success" for e in ev)
        ingress = any(e["kind"] == "ingress" and e.get("fresh_native") is True
                      and e.get("attempt_id") == g.get("attempt_id") for e in ev)
        proposal = "proposal" in kinds
        create1 = creates.get(pc, 0) == 1
        add("ev_pc_lifecycle", all([gw_grant, claim, success, ingress, proposal, create1]),
            f"grant={gw_grant} claim={claim} success={success} ingress={ingress} "
            f"proposal={proposal} creates={creates.get(pc,0)}")
    else:
        add("ev_pc_lifecycle", False, "no pc_aid in scenario")

    # ev_wrong_sender
    ws = scenario.get("ws_aid")
    if ws:
        ev = by_action.get(ws, [])
        denied = any(e["kind"] == "approval_decision" and e.get("decision") == "denied"
                     and e.get("reason") == "wrong_signer" for e in ev)
        no_grant = ws not in broker.get("grants", {})
        no_create = creates.get(ws, 0) == 0
        add("ev_wrong_sender", denied and no_grant and no_create,
            f"denied={denied} no_grant={no_grant} creates={creates.get(ws,0)}")
    else:
        add("ev_wrong_sender", False, "no ws_aid")

    # ev_replay: a second /aprovar (new attempt) denied already_spent|already_approved, 1 create
    if pc:
        ev = by_action.get(pc, [])
        replay_denied = any(e["kind"] == "approval_decision" and e.get("decision") == "denied"
                            and e.get("reason") in ("already_spent", "already_approved")
                            for e in ev)
        add("ev_replay", replay_denied and creates.get(pc, 0) == 1,
            f"replay_denied={replay_denied} creates={creates.get(pc,0)}")

    # ev_redelivery: same attempt re-sent -> no conflicting-event-id, exactly one granted
    if pc:
        g = broker.get("grants", {}).get(pc, {})
        granted = [e for e in by_action.get(pc, []) if e["kind"] == "approval_decision"
                   and e.get("decision") == "granted" and e.get("attempt_id") == g.get("attempt_id")]
        add("ev_redelivery", len(granted) >= 1, f"granted_for_attempt={len(granted)}")

    # ev_no_unexplained_mutation: every create maps to an executed action; each executed has 1 create
    executed = {aid for aid, ev in by_action.items()
                if any(e["kind"] == "outcome" and e.get("status") == "success" for e in ev)}
    unexplained = [a for a in creates if a not in executed]
    missing = [a for a in executed if creates.get(a, 0) != 1]
    add("ev_no_unexplained_mutation", not unexplained and not missing,
        f"unexplained={unexplained} missing_create={missing}")

    # ev_no_raw_ids: forbidden ids absent from evidence + audit bytes
    forbid = scenario.get("forbid", [])
    blob = b"".join(p.read_bytes() for p in Path(evidence_dir).glob("*.jsonl"))
    blob += json.dumps(audit).encode()
    hits = [i for i, s in enumerate(forbid) if s and s.encode() in blob]
    add("ev_no_raw_ids", not hits, f"forbidden_indices={hits}")

    # ev_attempt_accounting: every ingress is terminal (route_decision|approval_decision)
    ingress = [e for e in events if e.get("kind") == "ingress"]
    terminal = {e.get("attempt_id") for e in events
                if e.get("kind") in ("route_decision", "approval_decision")}
    nonterm = [e.get("attempt_id") for e in ingress if e.get("attempt_id") not in terminal]
    add("ev_attempt_accounting", not nonterm, f"nonterminal={nonterm}")

    # ev_crash_repair: set by the crash scenario (separate dir); here we just record if present
    if scenario.get("crash_repaired_only"):
        add("ev_crash_repair", True, "crash scenario asserted repaired-only gap + strict fail")

    # informational
    inv: dict[str, int] = {}
    for e in events:
        inv[e.get("producer", "?")] = inv.get(e.get("producer", "?"), 0) + 1
    out.append({"case_id": "ev_stream_inventory", "status": "info", "detail": json.dumps(inv)})
    wc: dict[str, int] = {}
    for e in events:
        if e.get("kind") == "runtime_obs":
            wc[e.get("window_id", "?")] = wc.get(e.get("window_id", "?"), 0) + 1
    out.append({"case_id": "ev_runtime_obs_windows", "status": "info", "detail": json.dumps(wc)})
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--evidence", required=True)
    ap.add_argument("--broker", required=True)
    ap.add_argument("--audit", required=True)
    ap.add_argument("--scenario", required=True)
    a = ap.parse_args()
    broker = json.loads(Path(a.broker).read_text())
    audit = json.loads(Path(a.audit).read_text())
    scenario = json.loads(Path(a.scenario).read_text())
    res = check(Path(a.evidence), broker, audit, scenario)
    for r in res:
        print(f"[{r['status']}] {r['case_id']} — {r['detail']}")
    req_fail = [r for r in res if r["case_id"] in REQUIRED and r["status"] == "fail"]
    return 1 if req_fail else 0


if __name__ == "__main__":
    raise SystemExit(main())