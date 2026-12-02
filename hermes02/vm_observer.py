#!/usr/bin/env python3
"""vm_observer — runtime_obs producer for the VM (P2 step 4).

Captures `docker events` for a bounded window and emits one `runtime_obs` evidence record per
rt_act_* container (create/start/destroy counts), keyed by window_id|container_id so a second
window for the same container is a DISTINCT event (opus step-4 Q4.2).

`docker events` has NO name filter, so we filter type=container + event=create|start|destroy and
match the rt_act_ prefix on Actor.Attributes.name in Python. --until is MANDATORY (else it blocks).

Run as hermes-dispatch (owns the rootless socket):
  python3 -m hermes02.vm_observer --since T0 --until T1 --window-id A
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import defaultdict


def _run_events(since: str, until: str) -> list[dict]:
    cmd = ["docker", "events", "--since", since, "--until", until,
           "--filter", "type=container", "--filter", "event=create",
           "--filter", "event=start", "--filter", "event=destroy",
           "--format", "{{json .}}"]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise SystemExit(f"docker events failed: {p.stderr.strip()}")
    out = []
    for ln in p.stdout.splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            out.append(json.loads(ln))
        except json.JSONDecodeError:
            continue
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", required=True)
    ap.add_argument("--until", required=True)
    ap.add_argument("--window-id", required=True)
    ap.add_argument("--state", default="/var/lib/hermes02")
    a = ap.parse_args()

    import os
    os.environ.setdefault("HERMES02_STATE", a.state)
    from hermes02.evidence import get_writer
    w = get_writer("vm_observer")

    counts: dict[str, dict] = defaultdict(lambda: {"create_count": 0, "start_count": 0,
                                                    "destroy_count": 0})
    names: dict[str, str] = {}
    for ev in _run_events(a.since, a.until):
        actor = ev.get("Actor", {})
        name = (actor.get("Attributes", {}) or {}).get("name", "")
        if not name.startswith("rt_act_"):
            continue
        cid = actor.get("ID", "")
        names[cid] = name
        action = ev.get("status", ev.get("Action", ""))
        c = counts[cid]
        if action == "create":
            c["create_count"] += 1
        elif action == "start":
            c["start_count"] += 1
        elif action in ("destroy", "die"):
            c["destroy_count"] += 1

    if not counts:
        # an empty window is still evidence: record that it was observed and saw no creates
        w.emit("runtime_obs", window_id=a.window_id, container_id="", container_name="",
               action_id=None, create_count=0, start_count=0, destroy_count=0)
    for cid, c in counts.items():
        name = names.get(cid, "")
        action_id = name[3:] if name.startswith("rt_") else None
        w.emit("runtime_obs", window_id=a.window_id, container_id=cid,
               container_name=name, action_id=action_id,
               create_count=c["create_count"], start_count=c["start_count"],
               destroy_count=c["destroy_count"])
    print(json.dumps({"window_id": a.window_id, "containers": len(counts)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())