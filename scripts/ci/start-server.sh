#!/usr/bin/env bash
# Start llama-server in the background for one model from eval/ci_models.json; wait for /health.
# Usage: scripts/ci/start-server.sh <model-id> <models-dir> <llama-server> <log>
set -euo pipefail
ID="$1"; MODELS="$2"; BIN="$3"; LOG="$4"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
mapfile -t ARGS < <(python3 - "$ROOT/eval/ci_models.json" "$ID" "$MODELS/$ID" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1])); spec = cfg["models"][sys.argv[2]]; d = sys.argv[3]
for f in spec["files"]:
    print("-m" if f["role"] == "model" else "--lora"); print(f"{d}/{f['file']}")
print("-c"); print(cfg["ctx"])
for a in spec.get("server_args", []): print(a)
PY
)
NPROC="$(nproc)"
nohup "$BIN" "${ARGS[@]}" --host 127.0.0.1 --port 8080 --alias "$ID" --jinja \
  -ngl 0 -t "$NPROC" --parallel 1 --cache-prompt > "$LOG" 2>&1 &
echo $! > "$LOG.pid"
for i in $(seq 1 180); do
  if curl -fs http://127.0.0.1:8080/health >/dev/null 2>&1; then echo "server ready after ${i}x2s"; exit 0; fi
  kill -0 "$(cat "$LOG.pid")" 2>/dev/null || { echo "llama-server exited"; tail -50 "$LOG"; exit 1; }
  sleep 2
done
echo "server not healthy after 360s"; tail -50 "$LOG"; exit 1
