#!/usr/bin/env bash
# Install the pinned hermes-agent (eval/ci_models.json "hermes_agent_sha", the same commit the VM
# test uses) with its own installer, and print the path of its `hermes` executable.
# Usage: scripts/ci/setup-hermes.sh [dest]   (default .ci/hermes-agent; re-runs reuse it)
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DEST="${1:-$ROOT/.ci/hermes-agent}"
SHA="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["hermes_agent_sha"])' "$ROOT/eval/ci_models.json")"
if [ "$(git -C "$DEST" rev-parse HEAD 2>/dev/null || true)" != "$SHA" ]; then
  rm -rf "$DEST"; mkdir -p "$DEST"
  git -C "$DEST" init -q
  git -C "$DEST" remote add origin https://github.com/NousResearch/hermes-agent.git
  git -C "$DEST" fetch -q --depth 1 origin "$SHA"
  git -C "$DEST" checkout -q FETCH_HEAD
fi
# --runtime-only: no test extras. Optional packages that fail to download (e.g. chromium) only warn.
(cd "$DEST" && bash setup-hermes.sh --runtime-only) >&2
# The environment pm selected for THIS checkout, located with pm's own resolver (install key of
# DEST, profile homes mapped to the native root). Never pick another checkout's install.
BIN="$(python3 -I - "$DEST" <<'PY'
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from pm.environments import install_state_dir
facts = install_state_dir(Path(sys.argv[1])) / "facts.json"
print(Path(json.loads(facts.read_text())["packages"]["venv"]["environment"]) / "bin" / "hermes")
PY
)" || { echo "no pm install recorded for $DEST" >&2; exit 1; }
[ -x "$BIN" ] || { echo "hermes executable not found after setup" >&2; exit 1; }
"$BIN" --version >&2 || true
echo "$BIN"
