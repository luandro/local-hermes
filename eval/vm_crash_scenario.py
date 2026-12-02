#!/usr/bin/env python3
"""vm_crash_scenario — isolated approve->emit crash test (P2 step 4, opus Q4.4).

Runs FULLY isolated (own HERMES02_STATE, FakeExecutor, no real Docker) so it never contaminates
the main evidence_join_clean / ev_no_unexplained_mutation. Simulates a crash between broker.approve()
and the gateway's approval_decision emit (os._exit, since the adapter swallows Exception), then a
dispatcher restart that must re-emit the approval via the pre-claim gate.

Asserts:
 (a) the grant's attempt has a gateway fresh-native ingress but NO gateway granted decision;
 (b) the dispatcher stream has `approval_decision granted repaired=True` at a producer_seq LOWER
     than its `claim` (the pre-claim gate ran);
 (c) validate_streams(crash/evidence, broker) has a gap rule=="approval-evidence-repaired-only";
 (d) the strict FATAL_IN_FRESH_RUN filter fails it (the case PASSES iff the strict check FAILS).

Run: python3 eval/vm_crash_scenario.py --state $(mktemp -d)
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class FakeExec:
    def execute(self, frozen, rt):
        return {"status": "success", "detail": {}}

    def status(self, rt):
        return "success"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--state", default=None)
    a = ap.parse_args()
    d = Path(a.state or tempfile.mkdtemp())
    (d / "evidence").mkdir(parents=True, exist_ok=True)
    (d / "deployment_id").write_text("crash-deploy-1\n")
    (d / "evidence" / "ref.key").write_bytes(os.urandom(32))
    cat = d / "catalog.min.json"
    cat.write_text(json.dumps({"entries": [{"slug": "hello-world", "verified": True,
        "image": "hello-world@sha256:" + "a" * 64, "ports": "", "volumes": []}]}))
    broker_path = d / "broker.json"
    audit_path = d / "audit" / "audit.json"

    env = dict(os.environ)
    env["HERMES02_STATE"] = str(d)
    env["HERMES02_BROKER"] = str(broker_path)
    env["HERMES02_AUDIT"] = str(audit_path)
    env["HERMES02_CATALOG"] = str(cat)
    env["HERMES02_OWNER_ID"] = "424242"
    env["HERMES02_CHAT_ID"] = "424242"
    env["HERMES02_BOT_ID"] = "999"
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)

    # subprocess 1: propose + approve, then os._exit before the approval_decision emit
    child = r'''
import os, sys
os.environ.setdefault("HERMES02_STATE", %r)
from hermes02 import adapter as A
from hermes02 import evidence as E
out = A.on_pre_llm_call(user_message="instala hello-world", turn_id="crash-turn")
aid = out["message"].split("/aprovar ")[1].split("\n")[0].strip()
# wrap emit so the granted approval_decision crashes the process (adapter swallows Exception)
w = E.get_writer("gateway")
orig = w.emit
def boom(kind, **kw):
    if kind == "approval_decision" and kw.get("decision") == "granted":
        os._exit(9)
    return orig(kind, **kw)
w.emit = boom
from types import SimpleNamespace as NS
src = NS(platform=NS(value="telegram"), chat_id="424242", chat_type="dm", user_id="424242",
         is_bot=False, message_id="crash-msg", profile=None, delivered_via_upstream_relay=False)
A.on_aprovar(aid, source=src, session_id="crash")
''' % (str(d),)
    r1 = subprocess.run([sys.executable, "-c", child], env=env)
    if r1.returncode != 9:
        print(f"FAIL: gateway child did not crash as expected (rc={r1.returncode})")
        return 1

    # subprocess 2: dispatcher restart -> pre-claim gate re-emits the approval, then claims
    child2 = r'''
import os, sys
os.environ.setdefault("HERMES02_STATE", %r)
from hermes02.broker import Broker, Provenance
from hermes02.registrar import Registrar
from hermes02.dispatcher import Dispatcher
from hermes02.evidence import get_writer, repair_projections, existing_event_ids
class FakeExec:
    def execute(self, frozen, rt): return {"status": "success", "detail": {}}
    def status(self, rt): return "success"
b = Broker(%r, owner_id="424242", chat_id="424242")
reg = Registrar(%r)
w = get_writer("dispatcher")
repair_projections(b, w, existing_event_ids(w.dir))
disp = Dispatcher(b, reg, FakeExec(), w)
for g in b.granted_actions():
    disp.dispatch(g["action_id"], g["action_hash"],
                  Provenance(g["owner_id"], g["chat_id"], g.get("bot_id",""),
                             g.get("profile","default"), g.get("session_id",""),
                             fresh_native=True),
                  attempt_id=g.get("attempt_id",""))
''' % (str(d), str(broker_path), str(audit_path))
    r2 = subprocess.run([sys.executable, "-c", child2], env=env)
    if r2.returncode != 0:
        print(f"FAIL: dispatcher child failed (rc={r2.returncode})")
        return 1

    # assertions
    from hermes02.evidence import load_streams
    from eval.evidence_join import validate_streams, FATAL_IN_FRESH_RUN
    broker = json.loads(broker_path.read_text())
    events = [r for s in load_streams(d / "evidence") for r in s["records"]]
    grant = next(iter(broker.get("grants", {}).values()))
    gwid = grant.get("attempt_id")
    gw_granted = any(e["kind"] == "approval_decision" and e.get("decision") == "granted"
                     and e.get("producer") == "gateway" for e in events)
    gw_ingress = any(e["kind"] == "ingress" and e.get("attempt_id") == gwid
                     and e.get("fresh_native") is True for e in events)
    disp_granted = [e for e in events if e["kind"] == "approval_decision"
                    and e.get("decision") == "granted" and e.get("repaired")
                    and e.get("producer") == "dispatcher"]
    disp_claim = [e for e in events if e["kind"] == "claim" and e.get("producer") == "dispatcher"]
    a_ok = gw_ingress and not gw_granted
    b_ok = bool(disp_granted) and bool(disp_claim) and \
        disp_granted[0]["producer_seq"] < disp_claim[0]["producer_seq"]
    vs = validate_streams(d / "evidence", broker=broker)
    c_ok = any(g["rule"] == "approval-evidence-repaired-only" for g in vs["gaps"])
    fatal = [g for g in vs["gaps"] if g["rule"] in FATAL_IN_FRESH_RUN]
    d_ok = bool(fatal)
    print(json.dumps({"a_ingress_no_gw_grant": a_ok, "b_preclaim_before_claim": b_ok,
                      "c_repaired_only_gap": c_ok, "d_strict_fails": d_ok}, indent=2))
    return 0 if (a_ok and b_ok and c_ok and d_ok) else 1


if __name__ == "__main__":
    raise SystemExit(main())