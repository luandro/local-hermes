#!/usr/bin/env bash
# run.sh — P1 VM acceptance harness for HERMES-02 (codex plan P1).
#
# Boots a FRESH Debian 12 guest under QEMU/KVM, shares this repo read-only (9p), and runs
# the ACTUAL install.sh + documented operator steps + a REAL inbound /aprovar through the
# INSTALLED systemd dispatcher + ROOTLESS Docker (the positive control), plus reboot/replay,
# socket-denial, and collector-outage recovery. Exercises real PID 1, systemd user managers,
# user namespaces, socket permissions, reboot, and process recovery — the layer a container
# cannot test.
#
# Results: $OUT/result.json (per-check pass/fail/skip) + $OUT/guest.log. The run is a
# fresh overlay each time (base image cached); the guest powers itself off when done.
#
# Usage: ./deploy/vm-test/run.sh [--keep] [--timeout SEC] [--smp N] [--mem MB]
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$DIR/../.." && pwd)"
WORK="${HERMES02_VM_WORK:-/tmp/opencode/hermes02-vm}"
OUT="$WORK/out"
BASE_URL="https://cloud.debian.org/images/cloud/bookworm/latest/debian-12-genericcloud-amd64.qcow2"
BASE="$WORK/base.qcow2"
OVERLAY="$WORK/overlay.qcow2"
SEEDDIR="$WORK/seed"
SEED="$SEEDDIR/seed.iso"
SERIAL="$WORK/serial.log"
KEEP=0; TIMEOUT=1500; SMP=4; MEM=4096
while [ $# -gt 0 ]; do case "$1" in
  --keep) KEEP=1;; --timeout) TIMEOUT="$2"; shift;; --smp) SMP="$2"; shift;; --mem) MEM="$2"; shift;;
  *) echo "unknown arg $1" >&2; exit 2;; esac; shift; done

log(){ printf '\033[1;34m==> \033[0m%s\n' "$*"; }
die(){ printf '\033[1;31m[err]\033[0m %s\n' "$*" >&2; exit 1; }

command -v qemu-system-x86_64 >/dev/null || die "qemu-system-x86_64 not found"
command -v qemu-img >/dev/null || die "qemu-img not found"
[ -r /dev/kvm ] || log "WARNING: /dev/kvm not accessible; falling back to TCG (very slow)"
ACCEL=tcg; [ -r /dev/kvm ] && ACCEL=kvm

mkdir -p "$WORK" "$OUT" "$SEEDDIR"
rm -f "$OUT"/result.json "$OUT"/checks.tsv "$OUT"/guest.log "$OUT"/.done "$OUT"/phase 2>/dev/null || true

# 1. base image (cached)
if [ ! -s "$BASE" ]; then
  log "downloading Debian 12 genericcloud (~347MB) -> $BASE"
  curl -fsSL -o "$BASE.part" "$BASE_URL" && mv "$BASE.part" "$BASE"
fi

# 2. fresh overlay (discarded on poweroff; base stays clean)
log "creating fresh overlay"
qemu-img create -f qcow2 -F qcow2 -b "$BASE" "$OVERLAY" >/dev/null

# 3. seed ISO (NoCloud: user-data + meta-data + repo tarball, unique instance-id)
log "building NoCloud seed ISO (with repo tarball)"
cp "$DIR/guest/user-data" "$SEEDDIR/user-data"
sed "s/PLACEHOLDER/$(date +%s)-$$/" "$DIR/guest/meta-data" > "$SEEDDIR/meta-data"
# minimal repo tarball — explicit allowlist (never include models/venv/.git).
# The guest only needs the installer + the hermes02 package + deploy units/harness.
# Stamp the source revision so the guest result records an exact git_sha (not "unknown").
GSHA="$(git -C "$REPO" rev-parse HEAD 2>/dev/null || echo unknown)"
printf '%s\n' "$GSHA" > "$SEEDDIR/githsha"
tar czf "$SEEDDIR/repo.tgz" -C "$REPO" \
  install.sh setup.sh serve.sh hermes02 deploy eval plugins 2>/dev/null || \
  tar czf "$SEEDDIR/repo.tgz" -C "$REPO" install.sh setup.sh serve.sh hermes02 deploy
# genisoimage isn't installed on the host; build the ISO in a throwaway Debian container.
docker run --rm -v "$SEEDDIR:/seed" debian:bookworm-slim sh -c '
  apt-get update -qq && apt-get install -y -qq genisoimage >/dev/null 2>&1 &&
  genisoimage -output /seed/seed.iso -volid cidata -joliet -rock \
    /seed/user-data /seed/meta-data /seed/repo.tgz /seed/githsha >/dev/null &&
  chmod 0644 /seed/seed.iso' >/dev/null
[ -s "$SEED" ] || die "seed ISO build failed (is docker running?)"

# 3b. host result sink (the guest POSTs result.json here over SLIRP 10.0.2.2)
log "starting host result sink on :8088"
python3 "$DIR/hostsrv.py" "$OUT" 8088 &
SRVPID=$!
trap 'kill "$SRVPID" 2>/dev/null || true' EXIT
sleep 1

# 4. boot (detached; serial to a log; guest powers off when the test completes)
log "booting fresh Debian 12 guest (accel=$ACCEL, smp=$SMP, mem=${MEM}MB)"
rm -f "$SERIAL"
QEMU=(qemu-system-x86_64
  -machine "accel=$ACCEL" -cpu host -smp "$SMP" -m "$MEM"
  -drive "file=$OVERLAY,if=virtio,format=qcow2"
  -drive "file=$SEED,if=virtio,format=raw,readonly=on,media=cdrom"
  -netdev user,id=n0 -device virtio-net-pci,netdev=n0
  -display none -serial "file:$SERIAL" -monitor none)
"${QEMU[@]}" &
QPID=$!
log "qemu pid=$QPID; waiting up to ${TIMEOUT}s for the guest to POST result.json"

# 5. bounded foreground wait for the done marker (deadline, not a detached watcher)
DEADLINE=$(( $(date +%s) + TIMEOUT ))
while [ ! -f "$OUT/.done" ]; do
  if ! kill -0 "$QPID" 2>/dev/null; then
    # guest powered off (or died); give the 9p writes a moment to flush
    sleep 2
    [ -f "$OUT/.done" ] && break
    log "qemu exited without .done (timeout or crash); collecting partial results"
    break
  fi
  [ "$(date +%s)" -ge "$DEADLINE" ] && { log "deadline reached; stopping qemu"; kill "$QPID" 2>/dev/null || true; break; }
  sleep 5
done
wait "$QPID" 2>/dev/null || true

# 6. report
echo
if [ -f "$OUT/result.json" ] && [ -s "$OUT/result.json" ]; then
  log "RESULT (per-check):"
  python3 - "$OUT/result.json" <<'PY'
import json,sys
try:
    r=json.load(open(sys.argv[1]))
except Exception as e:
    print("  (could not parse result.json:", e, ")"); sys.exit(0)
p=sum(1 for c in r["cases"] if c["status"]=="pass")
f=sum(1 for c in r["cases"] if c["status"]=="fail")
s=sum(1 for c in r["cases"] if c["status"]=="skip")
print(f"  pass={p} fail={f} skip={s}  deployment={r['gate']['deployment']} shippable={r['gate']['shippable']}")
for c in r["cases"]:
    print(f"  [{c['status']:4}] {c['case_id']:20} {c['observed']}")
PY
  [ "$KEEP" = "1" ] || { log "results in $OUT"; }
else
  log "NO result.json — guest did not finish. Last 40 serial lines:"
  tail -40 "$SERIAL" 2>/dev/null || true
fi
echo
log "artifacts: $OUT/result.json  $OUT/guest.log  $SERIAL"
[ "$KEEP" = "1" ] || log "(overlay kept for inspection; base cached at $BASE)"

# exit nonzero if any required deployment check failed
if [ -f "$OUT/result.json" ] && [ -s "$OUT/result.json" ]; then
  python3 - "$OUT/result.json" <<'PY'
import json,sys
try:
    r=json.load(open(sys.argv[1]))
    sys.exit(0 if r["gate"]["deployment"] else 1)
except Exception:
    sys.exit(1)
PY
fi