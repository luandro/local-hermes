#!/usr/bin/env bash
# Run the selected eval suites against the llama-server on 127.0.0.1:8080.
# Usage: scripts/ci/run-suites.sh <model-id> <suites csv> <repeats> <out-dir>
# Suites: cb-route, cb-agent (community behaviour), ops (bilingual ops fixtures, auto skills).
# A suite's pass rate is reported, not gated; report.py --gate decides the job status.
set -uo pipefail
ID="$1"; SUITES="$2"; REPEATS="$3"; OUT="$4"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
mkdir -p "$OUT"
IFS=',' read -ra LIST <<< "$SUITES"
for s in "${LIST[@]}"; do
  echo "::group::$s"
  case "$s" in
    cb-route) python3 "$ROOT/eval/cb_eval.py" --mode route --model "$ID" --repeats "$REPEATS" --timeout 120 --out "$OUT/cb-route.json" ;;
    cb-agent) python3 "$ROOT/eval/cb_eval.py" --mode agent --model "$ID" --repeats "$REPEATS" --timeout 300 --out "$OUT/cb-agent.json" ;;
    ops)      python3 "$ROOT/eval/ops_eval.py" --skill-mode auto --model "$ID" --repeats "$REPEATS" --timeout 300 --out "$OUT/ops.json" ;;
    *) echo "unknown suite $s"; exit 2 ;;
  esac
  echo "suite $s exit=$?"
  echo "::endgroup::"
done
exit 0
