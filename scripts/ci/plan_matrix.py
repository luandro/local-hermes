#!/usr/bin/env python3
"""Build the model-eval job matrix from eval/ci_models.json and the trigger.

Env: EVENT (pull_request|schedule|workflow_dispatch|push), MODELS ("pr", "nightly" or ids),
ARCH (x64|arm64|both), SUITES, REPEATS. Prints matrix=<json> for $GITHUB_OUTPUT.
"""
import json
import os
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[2]
RUNNERS = {"x64": "ubuntu-24.04", "arm64": "ubuntu-24.04-arm"}


def plan(event, models, arch, suites, repeats):
    cfg = json.loads((ROOT / "eval/ci_models.json").read_text())["models"]
    if event == "pull_request":
        models, arch, suites, repeats = "pr", "x64", "cb-route,cb-agent", "1"
    elif event == "schedule":
        models, arch, suites, repeats = "nightly", "x64", "cb-route,cb-agent,ops", "1"
    models = models or "nightly"
    if models in ("pr", "nightly"):
        ids = [m for m, s in cfg.items() if models in s["tiers"]]
    else:
        ids = [m.strip() for m in models.split(",") if m.strip()]
        unknown = [m for m in ids if m not in cfg]
        if unknown:
            raise SystemExit("unknown model ids: " + ", ".join(unknown))
    arches = ["x64", "arm64"] if arch == "both" else [arch or "x64"]
    include = [{"model": m, "arch": a, "runner": RUNNERS[a], "suites": suites or "cb-route,cb-agent,ops",
                "repeats": str(repeats or "1")} for m in ids for a in arches]
    return {"include": include}


if __name__ == "__main__":
    e = os.environ
    print("matrix=" + json.dumps(plan(e.get("EVENT", ""), e.get("MODELS", ""), e.get("ARCH", ""),
                                      e.get("SUITES", ""), e.get("REPEATS", ""))))
