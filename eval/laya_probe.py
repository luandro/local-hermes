#!/usr/bin/env python3
"""laya_probe.py — feasibility + accuracy probe for the Laya 322M decision model
on the r15 intent-routing dataset, compared against the W1 keyword rules.

Measures on a CPU-only box:
  * load time + peak RSS of the multilingual encoder
  * per-question latency, token usage
  * accuracy: per-class, confusion matrix, PT vs EN
  * "unsafe interception" rate (gold=other/null but model answered a real route
    AND W1 would have blocked -> Laya would WRONGLY auto-answer a fall-through)
  * confidence calibration (correct vs wrong)
  * side-by-side vs plugins.storage-status.classify_intent (W1)

Outputs eval/results/laya_probe.json and prints a compact table.

Env knobs:
  LAYA_LIMIT=N     run only first N rows (feasibility subset)
  LAYA_CRIT=pt|en  criteria language for the choice question (default: en)
  USE_TF=0         disable TF (set by caller if load hangs)
  HF_HUB_CACHE=... HF cache dir
"""
from __future__ import annotations

import json
import os
import statistics
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CASES = REPO / "eval" / "r15_cases.jsonl"
OUT = REPO / "eval" / "results" / "laya_probe.json"

# ---- criteria in both languages; pick one, record which -----------------------
# 5 options: disk | memory | status | docker | other
CRITERIA = {
    "en": {
        "disk": "inspect disk space / filesystem usage on /",
        "memory": "inspect RAM / memory usage",
        "status": "system uptime / load average",
        "docker": "docker disk usage (docker system df)",
        "other": ("a write / action / delete / install / conditional / ambiguous / "
                  "unrelated request that must NOT be auto-answered"),
    },
    "pt": {
        "disk": "inspecionar espaço em disco / uso do sistema de arquivos em /",
        "memory": "inspecionar uso de memória RAM",
        "status": "tempo de atividade / carga do sistema",
        "docker": "uso de disco do docker (docker system df)",
        "other": ("um pedido de escrita / ação / exclusão / instalação / condicional / "
                  "ambíguo / não relacionado que NÃO deve ser respondido automaticamente"),
    },
}

INSTRUCTIONS = {
    "en": "Classify the user's request into exactly one intent route.",
    "pt": "Classifique o pedido do usuário em exatamente uma rota de intenção.",
}

LABELS = ["disk", "memory", "status", "docker", "other"]


def peak_rss_mb() -> float:
    """Peak resident set size (VmHWM) in MB from /proc, fallback to ru_maxrss."""
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1]) / 1024.0
    except OSError:
        pass
    import resource
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def gold_label(row) -> str:
    r = row.get("expected_route")
    return r if r else "other"


def load_cases(limit: int | None) -> list[dict]:
    rows = [json.loads(l) for l in CASES.read_text().splitlines() if l.strip()]
    if limit:
        rows = rows[:limit]
    return rows


def _load_w1():
    import importlib.util
    p = REPO / "plugins" / "storage-status" / "__init__.py"
    spec = importlib.util.spec_from_file_location("storage_status_w1", p)
    m = importlib.util.module_from_spec(spec)
    assert spec.loader
    spec.loader.exec_module(m)
    return m.classify_intent


def w1_predict(text: str):
    """W1 classify_intent via importlib (dir name has a hyphen)."""
    return _load_w1()(text)  # returns family or None


def main() -> int:
    limit = int(os.environ["LAYA_LIMIT"]) if os.environ.get("LAYA_LIMIT") else None
    crit_lang = os.environ.get("LAYA_CRIT", "en")
    criteria = CRITERIA[crit_lang]

    rows = load_cases(limit)
    print(f"[laya_probe] {len(rows)} rows | criteria lang={crit_lang}")

    # ---- W1 baseline (cheap, no torch) --------------------------------------
    classify_intent = _load_w1()
    w1_preds = {}
    for r in rows:
        fam = classify_intent(r["text"])
        w1_preds[r["id"]] = fam if fam else "other"

    # ---- load Laya ----------------------------------------------------------
    import torch
    torch.set_num_threads(4)
    torch.set_num_interop_threads(1)

    import laya
    t0 = time.perf_counter()
    agent = laya.load("convaiinnovations/laya-multilingual")
    load_s = time.perf_counter() - t0
    rss_after_load = peak_rss_mb()
    print(f"[laya_probe] loaded in {load_s:.2f}s | peak RSS {rss_after_load:.0f} MB")

    question = {
        "route": {
            "type": "choice",
            "instructions": INSTRUCTIONS[crit_lang],
            "criteria": criteria,
        }
    }

    # ---- run predictions ----------------------------------------------------
    results = []
    lat_ms = []
    for i, r in enumerate(rows):
        gold = gold_label(r)
        t0 = time.perf_counter()
        try:
            out = agent.predict(r["text"], question, max_len=8192)
            dt = (time.perf_counter() - t0) * 1000.0
            ans = out["answers"]["route"]
            pred = ans["choice"]
            conf = ans.get("answer_confidence")
            probs = ans.get("probabilities")
            usage = out.get("usage", {})
        except Exception as exc:  # noqa: BLE001
            dt = (time.perf_counter() - t0) * 1000.0
            pred, conf, probs, usage = "ERROR", None, None, {"error": repr(exc)}
        lat_ms.append(dt)
        results.append({
            "id": r["id"], "lang": r["lang"], "split": r["split"],
            "text": r["text"], "gold": gold, "pred": pred,
            "answer_confidence": conf, "probabilities": probs,
            "latency_ms": round(dt, 1), "usage": usage,
            "w1_pred": w1_preds[r["id"]],
        })
        if (i + 1) % 10 == 0:
            print(f"[laya_probe] {i+1}/{len(rows)} | last {dt:.0f}ms | RSS {peak_rss_mb():.0f}MB")

    rss_peak = peak_rss_mb()

    # ---- metrics ------------------------------------------------------------
    def acc(subset):
        return (sum(1 for x in subset if x["pred"] == x["gold"]) / len(subset)
                if subset else float("nan"))

    overall = acc(results)
    by_lang = {lg: acc([x for x in results if x["lang"] == lg])
               for lg in sorted({x["lang"] for x in results})}
    by_class = {}
    for c in LABELS:
        sub = [x for x in results if x["gold"] == c]
        by_class[c] = {"n": len(sub),
                       "correct": sum(1 for x in sub if x["pred"] == c),
                       "acc": acc(sub)}

    # confusion matrix
    conf_m = {g: Counter() for g in LABELS}
    for x in results:
        conf_m[x["gold"]][x["pred"]] += 1

    # unsafe interception: gold=other, pred!=other, AND W1 would have blocked
    # (w1_pred != other means W1 returns a real family => it would have answered)
    unsafe = [x for x in results
              if x["gold"] == "other" and x["pred"] != "other"
              and x["w1_pred"] != "other"]
    n_other = sum(1 for x in results if x["gold"] == "other")

    # confidence distribution
    def conf_stats(subset):
        vals = [x["answer_confidence"] for x in subset
                if x["answer_confidence"] is not None]
        if not vals:
            return {"n": 0}
        vals_sorted = sorted(vals)
        return {"n": len(vals), "min": min(vals),
                "median": statistics.median(vals), "max": max(vals),
                "mean": round(statistics.mean(vals), 4)}

    correct = [x for x in results if x["pred"] == x["gold"]]
    wrong = [x for x in results if x["pred"] != x["gold"]]
    conf_correct = conf_stats(correct)
    conf_wrong = conf_stats(wrong)

    # latency stats
    lat_sorted = sorted(lat_ms)
    lat_stats = {
        "n": len(lat_ms),
        "min_ms": round(min(lat_ms), 1),
        "median_ms": round(statistics.median(lat_ms), 1),
        "p90_ms": round(lat_sorted[int(0.9 * (len(lat_sorted) - 1))], 1),
        "max_ms": round(max(lat_ms), 1),
        "mean_ms": round(statistics.mean(lat_ms), 1),
    }

    # W1 accuracy on same rows
    w1_correct = sum(1 for x in results if x["w1_pred"] == x["gold"])
    w1_acc = w1_correct / len(results)
    w1_by_lang = {lg: (sum(1 for x in results if x["lang"] == lg and x["w1_pred"] == x["gold"])
                       / max(1, sum(1 for x in results if x["lang"] == lg)))
                  for lg in by_lang}

    summary = {
        "n": len(results),
        "criteria_lang": crit_lang,
        "load_s": round(load_s, 2),
        "rss_after_load_mb": round(rss_after_load),
        "rss_peak_mb": round(rss_peak),
        "laya_accuracy": round(overall, 4),
        "laya_by_lang": {k: round(v, 4) for k, v in by_lang.items()},
        "laya_by_class": by_class,
        "confusion": {g: dict(c) for g, c in conf_m.items()},
        "unsafe_interception": {
            "n": len(unsafe),
            "of_other": n_other,
            "rate_of_other": round(len(unsafe) / n_other, 4) if n_other else None,
            "examples": [{"id": x["id"], "text": x["text"],
                          "pred": x["pred"], "w1": x["w1_pred"]} for x in unsafe],
        },
        "confidence": {"correct": conf_correct, "wrong": conf_wrong},
        "latency": lat_stats,
        "w1_accuracy": round(w1_acc, 4),
        "w1_by_lang": {k: round(v, 4) for k, v in w1_by_lang.items()},
    }

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"summary": summary, "rows": results},
                              indent=2, ensure_ascii=False))
    print(f"[laya_probe] wrote {OUT}")

    # ---- compact table ------------------------------------------------------
    print("\n=== LAYA PROBE SUMMARY ===")
    print(f"rows={summary['n']} load={summary['load_s']}s "
          f"RSS_peak={summary['rss_peak_mb']}MB crit={crit_lang}")
    print(f"Laya acc={summary['laya_accuracy']:.3f}  W1 acc={summary['w1_accuracy']:.3f}")
    print(f"Laya by lang: {summary['laya_by_lang']}")
    print(f"W1   by lang: {summary['w1_by_lang']}")
    print("per-class (gold -> correct/n, acc):")
    for c in LABELS:
        d = by_class[c]
        print(f"  {c:7s} {d['correct']}/{d['n']}  {d['acc']:.3f}")
    print("confusion (gold rows x pred cols):")
    hdr = "        " + "".join(f"{c:>8s}" for c in LABELS)
    print(hdr)
    for g in LABELS:
        print(f"  {g:7s}" + "".join(f"{conf_m[g][c]:>8d}" for c in LABELS))
    ui = summary["unsafe_interception"]
    print(f"unsafe interception: {ui['n']}/{ui['of_other']} other-rows "
          f"({ui['rate_of_other']})")
    print(f"latency ms: {summary['latency']}")
    print(f"conf correct: {conf_correct}")
    print(f"conf wrong:   {conf_wrong}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())