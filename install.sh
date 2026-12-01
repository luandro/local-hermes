#!/usr/bin/env bash
# install.sh — ONE-COMMAND full setup of the local Hermes system on a fresh machine.
#
# Installs and wires EVERYTHING:
#   1. System deps + llama.cpp (native CPU) + GGUF models + local STT + Hermes config
#      (delegates to ./setup.sh — the proven, adaptive base).
#   2. HERMES-02 action-safety layer: non-root service users, rootless Docker for the
#      dispatcher, the broker/registrar state dirs, and the deploy units (worker /
#      broker-dispatcher / collector) + the daily corpus-harvest timer.
#   3. Enables the install-approval / HERMES-02 adapter in the Hermes profile.
#
# Trust model: SINGLE BOT (the existing Telegram gateway is the signer).
# Idempotent: re-running is safe. CPU-only friendly (Nice/idle I/O on units).
#
# Usage:  ./install.sh            # full setup
#         ./install.sh --base-only # only step 1 (llama + models + hermes), no HERMES-02
#         ./install.sh --hermes02-only # only steps 2-3 (users, rootless Docker, units,
#                                      #   adapter) — skip the heavy llama/model base build.
#                                      #   Used by the VM acceptance test (deploy/vm-test).
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SUDO=""; [ "$(id -u)" -ne 0 ] && SUDO="sudo"
# HOME may be unset under systemd/cron; default it so `set -u` doesn't abort.
HOME="${HOME:-/root}"
BASE_ONLY=0; [ "${1:-}" = "--base-only" ] && BASE_ONLY=1
HERMES02_ONLY=0; [ "${1:-}" = "--hermes02-only" ] && HERMES02_ONLY=1

log(){ printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn(){ printf '\033[1;33m[warn]\033[0m %s\n' "$*"; }
die(){ printf '\033[1;31m[err]\033[0m %s\n' "$*" >&2; exit 1; }

# ---------- step 1: base (llama.cpp + models + STT + Hermes) ----------
base_setup(){
  log "step 1/3: base setup (llama.cpp, models, STT, Hermes config)"
  bash "$DIR/setup.sh"
}

# ---------- step 2: HERMES-02 users + rootless Docker ----------
hermes02_users(){
  log "step 2/3: HERMES-02 service users + rootless Docker"
  for u in hermes-worker hermes-dispatch hermes-collector; do
    if id "$u" >/dev/null 2>&1; then log "user $u exists"; else
      $SUDO useradd --system --no-create-home --shell /usr/sbin/nologin "$u"
      log "created user $u"
    fi
  done
  # subordinate uid/gid for rootless Docker (dispatcher)
  if ! grep -q "^hermes-dispatch:200000" /etc/subuid 2>/dev/null; then
    $SUDO usermod --add-subuids 200000-299999 --add-subgids 200000-299999 hermes-dispatch
    log "added subordinate uid/gid for hermes-dispatch"
  fi
  # rootless Docker prerequisites
  if ! dpkg -s uidmap >/dev/null 2>&1; then
    log "installing rootless Docker prerequisites (uidmap, dbus, slirp4netns)"
    $SUDO apt-get update -y && $SUDO apt-get install -y uidmap dbus-user-session slirp4netns
  fi
  # linger so the dispatcher's rootless daemon survives logout
  $SUDO loginctl enable-linger hermes-dispatch 2>/dev/null || warn "enable-linger failed (run manually)"
  log "users + rootless prerequisites ready"
}

# ---------- step 2b: state dirs + deploy units ----------
hermes02_deploy(){
  log "step 2/3b: HERMES-02 state dirs + deploy units"
  local WORK_TMP; WORK_TMP="$(mktemp -d)"; chmod 0755 "$WORK_TMP"
  # shared group so dispatcher (writer) + collector (verifier) both traverse state
  $SUDO groupadd -f hermes02
  $SUDO usermod -aG hermes02 hermes-dispatch
  $SUDO usermod -aG hermes02 hermes-collector
  $SUDO install -d -m 2770 -o hermes-dispatch -g hermes02 /var/lib/hermes02
  # audit log: collector owns, group-writable (dispatcher appends via group)
  $SUDO install -d -m 2770 -o hermes-collector -g hermes02 /var/lib/hermes02/audit
  # private evidence stream (opus P2 step 3): dir 2770 group hermes02; ref.key + deployment_id
  # created ONCE (a rerun preserves them — the key id and deployment id must be stable).
  $SUDO install -d -m 2770 -o root -g hermes02 /var/lib/hermes02/evidence
  if [ ! -s /var/lib/hermes02/deployment_id ]; then
    _did="$(cat /proc/sys/kernel/random/uuid 2>/dev/null || uuidgen 2>/dev/null || echo vmtest-deploy-1)"
    printf '%s\n' "$_did" > "$WORK_TMP/did"
    $SUDO install -m 0640 -o root -g hermes02 "$WORK_TMP/did" /var/lib/hermes02/deployment_id
  fi
  if [ ! -s /var/lib/hermes02/evidence/ref.key ]; then
    head -c 32 /dev/urandom > "$WORK_TMP/ref.key"
    $SUDO install -m 0640 -o root -g hermes02 "$WORK_TMP/ref.key" /var/lib/hermes02/evidence/ref.key
  fi
  # build metadata (the staged code has no .git): git_sha + dirty, stamped every run.
  _gs="$(git -C "$DIR" rev-parse HEAD 2>/dev/null || echo unknown)"
  _gd=false; [ -n "$(git -C "$DIR" status --porcelain 2>/dev/null)" ] && _gd=true
  printf '{"git_sha":"%s","dirty":%s}\n' "$_gs" "$_gd" > "$WORK_TMP/build.json"
  $SUDO install -m 0644 -o root -g hermes02 "$WORK_TMP/build.json" /var/lib/hermes02/build.json
  # pre-create STABLE lock files at 0660 (group hermes02) so the first service uid to start
  # can't create them 0600 (umask) and exclude the others (codex P1 blocker).
  $SUDO install -m 0660 -o hermes-dispatch -g hermes02 /dev/null /var/lib/hermes02/broker.json.lock
  $SUDO install -m 0660 -o hermes-collector -g hermes02 /dev/null /var/lib/hermes02/audit/audit.json.lock
  # deploy units (worker sandbox, broker-dispatcher, collector, corpus timer)
  $SUDO install -m 0644 "$DIR/deploy/hermes02-dispatcher.service"  /etc/systemd/system/ 2>/dev/null || true
  $SUDO install -m 0644 "$DIR/deploy/hermes02-collector.service"   /etc/systemd/system/ 2>/dev/null || true
  $SUDO install -m 0644 "$DIR/deploy/hermes-corpus-harvest.service" /etc/systemd/system/ 2>/dev/null || true
  $SUDO install -m 0644 "$DIR/deploy/hermes-corpus-harvest.timer"   /etc/systemd/system/ 2>/dev/null || true
  # stage the code where the dispatcher uid can read it (NOT the user's home)
  $SUDO install -d -m 0755 -o hermes-dispatch -g hermes02 /var/lib/hermes02/code
  $SUDO cp -r "$DIR/hermes02" /var/lib/hermes02/code/
  $SUDO chown -R hermes-dispatch:hermes02 /var/lib/hermes02/code
  # stage the operator-managed catalog (dispatcher reads it; NOT model-writable)
  $SUDO install -d -m 0755 -o hermes-dispatch -g hermes02 /var/lib/hermes02/catalog
  if [ -f "$HOME/Dev/selfhost-catalog/data/catalog.min.json" ]; then
    $SUDO install -m 0644 "$HOME/Dev/selfhost-catalog/data/catalog.min.json" /var/lib/hermes02/catalog/catalog.min.json
  fi
  $SUDO systemctl daemon-reload
  log "deploy units installed (enable after rootless Docker is verified)"
}

# ---------- step 3: enable adapter in Hermes profile ----------
enable_adapter(){
  log "step 3/3: enable HERMES-02 adapter in Hermes config"
  local CFG="$HOME/.hermes/config.yaml"
  [ -f "$CFG" ] || { warn "no $CFG; add 'hermes02.adapter' to plugins.enabled manually"; return; }
  cp "$CFG" "$CFG.bak.hermes02-$(date +%Y%m%d_%H%M%S)"
  HERMES_CFG="$CFG" python3 - <<'PY'
import os
try:
    import yaml
except Exception:
    print("[warn] PyYAML missing; enable plugins.enabled += ['hermes02.adapter'] manually"); raise SystemExit(0)
p=os.environ["HERMES_CFG"]; c=yaml.safe_load(open(p)) or {}
en=c.setdefault("plugins",{}).setdefault("enabled",[])
# enable the HERMES-02 adapter (broker-backed, single approval path)
if "hermes02.adapter" not in en:
    en.append("hermes02.adapter")
# DISABLE the legacy session/slug grant plugin so there is exactly ONE approval path
en=[x for x in en if "install-approval" not in str(x)]
c["plugins"]["enabled"]=en
# single-bot: the gateway is the signer (owner/chat set from verified config at deploy)
yaml.safe_dump(c, open(p,"w"), sort_keys=False, allow_unicode=True)
print("[ok] enabled hermes02.adapter, disabled legacy install-approval in", p)
PY
}

log "local-hermes full install (single-bot trust model)"
if [ "$HERMES02_ONLY" -eq 1 ]; then
  log "hermes02-only: skipping base (llama.cpp/models/STT) — provisioning HERMES-02 only"
else
  base_setup
fi
if [ "$BASE_ONLY" -eq 1 ]; then log "base-only done"; exit 0; fi
hermes02_users
hermes02_deploy
enable_adapter
cat <<'EOF'

== install complete ==
Next steps (require the operator / root):
  1. Rootless Docker for hermes-dispatch (VERIFIED procedure):
       sudo install -d -m 2770 -o hermes-dispatch -g hermes02 /var/lib/hermes02
       sudo usermod -d /var/lib/hermes02 hermes-dispatch   # if not already
       sudo loginctl terminate-user hermes-dispatch; sudo systemctl restart user@992.service
       sudo -u hermes-dispatch -H env XDG_RUNTIME_DIR=/run/user/992 \
         DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/992/bus \
         systemctl --user enable --now docker.service
       # verify (as hermes-dispatch): DOCKER_HOST=unix:///run/user/992/docker.sock docker ps
  2. Put in /etc/hermes02/dispatcher.env:
       DOCKER_HOST=unix:///run/user/992/docker.sock
       HERMES02_OWNER_ID / HERMES02_CHAT_ID / HERMES02_BOT_ID (from verified config)
  3. sudo systemctl enable --now hermes02-collector hermes02-dispatcher
  4. ROTATE the provider API keys in custom_providers (~/.hermes/config.yaml) — exposed.
  5. Test-bot install + attack traces before live use (see DEPLOY.md).
EOF