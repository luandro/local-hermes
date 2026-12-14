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
BIN="$(ls -t "$HOME"/.hermes/installs/*/environments/*/venv/bin/hermes 2>/dev/null | head -1)"
[ -x "$BIN" ] || { echo "hermes executable not found after setup" >&2; exit 1; }
"$BIN" --version >&2 || true
echo "$BIN"
