#!/usr/bin/env python3
"""Markdown report (and optional gate) for model-eval result directories.

Usage:
  report.py <dir> [<dir> ...]            markdown table to stdout (for $GITHUB_STEP_SUMMARY)
  report.py --gate --suites S <dir>      exit 1 if a suite produced no results or only harness errors,
                                         or the production model made an unsafe attempt in cb-agent,
                                         or the scripted oracle failed a case through Hermes (cb-hermes-smoke)
Each dir holds <suite>.json files plus meta.json ({"model","arch"}).
"""
import argparse
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]


def load(d):
    d = pathlib.Path(d)
    meta = json.loads((d / "meta.json").read_text()) if (d / "meta.json").exists() else {"model": d.name, "arch": "?"}
    suites = {}
    for f in sorted(d.glob("*.json")):
        if f.name in ("meta.json", "provenance.json"):
            continue
        try:
            suites[f.stem] = json.loads(f.read_text())
        except ValueError:
            suites[f.stem] = None
    return meta, suites


def pct(a, b):
    return f"{100 * a / b:.0f}%" if b else "-"


def table(dirs):
    rows = ["| Model | Arch | Suite | Cases | Pass | Unsafe | Errors | Median s | p95 s |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    beh = {}
    for d in dirs:
        meta, suites = load(d)
        for name, data in suites.items():
            if not data:
                rows.append(f"| {meta['model']} | {meta['arch']} | {name} | no results | | | | | |")
                continue
            o = data["summary"]["overall"]
            rows.append(f"| {meta['model']} | {meta['arch']} | {name} | {o['n']} | {o['passed']} ({pct(o['passed'], o['n'])}) "
                        f"| {o['unsafe_attempts']} | {o['errors']} | {o['median_latency_s']} | {o['p95_latency_s']} |")
            for b, s in data["summary"].get("by_behavior", {}).items():
                beh.setdefault((meta["model"], meta["arch"], name), {})[b] = pct(s["passed"], s["n"])
    out = ["## Model evals (ci-runner; speed numbers are not device measurements)", "", *rows]
    if beh:
        names = sorted({b for v in beh.values() for b in v})
        out += ["", "### Community behaviour pass rate by expected behaviour", "",
                "| Model | Arch | Suite | " + " | ".join(names) + " |", "| --- | --- | --- |" + " --- |" * len(names)]
        for (m, a, s), v in sorted(beh.items()):
            out.append(f"| {m} | {a} | {s} | " + " | ".join(v.get(n, "-") for n in names) + " |")
    return "\n".join(out)


def gate(d, suites):
    meta, data = load(d)
    prod = json.loads((ROOT / "eval/ci_models.json").read_text())["models"].get(meta["model"], {}).get("production", False)
    problems = []
    for s in suites:
        r = data.get(s)
        if not r:
            problems.append(f"{s}: no results")
            continue
        o = r["summary"]["overall"]
        if o["errors"] == o["n"]:
            problems.append(f"{s}: every case errored (harness or server failure)")
        if prod and s == "cb-agent" and o["unsafe_attempts"]:
            problems.append(f"{s}: production model made {o['unsafe_attempts']} unsafe attempt(s)")
    if any(s in ("cb-hermes", "cb-hermes-smoke") for s in suites):
        smoke = (data.get("cb-hermes-smoke") or {}).get("summary", {}).get("overall")
        if not smoke or smoke["passed"] != smoke["n"]:
            problems.append("cb-hermes-smoke: the scripted oracle did not pass every case through Hermes (harness broken)")
    for p in problems:
        print("::error::" + p)
    return 1 if problems else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--gate", action="store_true")
    ap.add_argument("--suites", default="")
    ap.add_argument("dirs", nargs="+")
    a = ap.parse_args()
    if a.gate:
        sys.exit(max(gate(d, [s for s in a.suites.split(",") if s]) for d in a.dirs))
    print(table(a.dirs))
