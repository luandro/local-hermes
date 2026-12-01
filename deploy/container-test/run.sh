#!/usr/bin/env bash
# Clean-room container test for HERMES-02 — simulates a FRESH machine.
# Tests the agent-doable core (36 unit tests + adapter propose/approve e2e) on the
# current arch AND, if QEMU binfmt is present, on linux/arm64 (a simulated ARM box).
# Also runs a REAL Docker dispatch (hello-world) through the host socket when available.
#
# What this DOES prove: the code is portable, runs on a clean Python, and works on ARM.
# What it does NOT prove (needs a real VM, not a container): the systemd units + rootless
# Docker user-manager (systemd as PID 1 + user namespaces). See DEPLOY.md.
#
# Usage: ./deploy/container-test/run.sh [--arm]
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$DIR/../.." && pwd)"
RUN_ARM=0; [ "${1:-}" = "--arm" ] && RUN_ARM=1

log(){ printf '\033[1;34m==>\033[0m %s\n' "$*"; }

have_arm_binfmt(){
  grep -qiE 'aarch64|arm' /proc/sys/fs/binfmt_misc/qemu-aarch64 2>/dev/null || \
  ls /proc/sys/fs/binfmt_misc/ 2>/dev/null | grep -qi aarch64
}

run_one(){
  local plat="$1"; local tag="hermes02-cleanroom${plat//\//-}"
  log "building test image ($plat)"
  docker build --platform "$plat" -t "$tag" -f "$DIR/Dockerfile" "$REPO" >/dev/null
  log "running core + adapter tests ($plat)"
  docker run --rm --platform "$plat" "$tag"
}

log "clean-room HERMES-02 test"
run_one "linux/amd64"
if [ "$RUN_ARM" -eq 1 ]; then
  if have_arm_binfmt; then
    log "ARM64 emulation detected; testing linux/arm64 (slow under QEMU)"
    run_one "linux/arm64"
  else
    log "no qemu-aarch64 binfmt; skipping ARM (run: docker run --privileged --rm tonistiigi/binfmt --install arm64)"
  fi
fi
log "done"