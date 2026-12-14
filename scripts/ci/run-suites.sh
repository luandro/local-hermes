#!/usr/bin/env bash
# Run the selected eval suites against the llama-server on 127.0.0.1:8080.
# Usage: scripts/ci/run-suites.sh <model-id> <suites csv> <repeats> <out-dir>
# Suites: cb-route, cb-agent (community behaviour), ops (bilingual ops fixtures, auto skills),
#   cb-hermes (community behaviour through the real pinned hermes-agent; installs it first and runs
#   a scripted-oracle smoke pass, cb-hermes-smoke, which must be 100% before the model counts),
#   cb-hermes-smoke (only the oracle pass: tests the harness without a model).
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
    cb-hermes|cb-hermes-smoke)
      HERMES_BIN="${HERMES_BIN:-$("$ROOT/scripts/ci/setup-hermes.sh")}" || { echo "hermes setup failed"; continue; }
      python3 "$ROOT/scripts/ci/oracle_llm.py" 18080 & ORACLE=$!
      sleep 1
      python3 "$ROOT/eval/cb_eval.py" --mode hermes --hermes "$HERMES_BIN" --base http://127.0.0.1:18080/v1 \
        --model oracle --timeout 120 --out "$OUT/cb-hermes-smoke.json"
      kill "$ORACLE" 2>/dev/null
      if [ "$s" = cb-hermes ]; then
        if python3 -c 'import json,sys;o=json.load(open(sys.argv[1]))["summary"]["overall"];sys.exit(o["passed"]!=o["n"])' "$OUT/cb-hermes-smoke.json"; then
          python3 "$ROOT/eval/cb_eval.py" --mode hermes --hermes "$HERMES_BIN" --model "$ID" --repeats "$REPEATS" \
            --timeout 600 --out "$OUT/cb-hermes.json"
        else
          echo "::error::cb-hermes-smoke: the scripted oracle did not pass every case through Hermes; harness broken, skipping the model run"
        fi
      fi ;;
    *) echo "unknown suite $s"; exit 2 ;;
  esac
  echo "suite $s exit=$?"
  echo "::endgroup::"
done
exit 0
