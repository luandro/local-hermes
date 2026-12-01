# DEPLOY.md — full local Hermes system (Hermes + Docker + local LLM + HERMES-02)

One command on a fresh machine:
```bash
./install.sh
```
This installs and wires the WHOLE system. Trust model: **single bot** (the existing
Telegram gateway is the signer). CPU-only friendly.

## What install.sh does
1. **Base** (delegates to `setup.sh`): system deps, builds `llama.cpp` (native CPU), downloads
   the LFM3-1.7B + merged LoRA GGUF, sets up local STT (Parakeet pt-BR), wires
   `~/.hermes/config.yaml` to the local server.
2. **HERMES-02 users + rootless Docker**: creates `hermes-worker` / `hermes-dispatch` /
   `hermes-collector` system users, subordinate UID/GID for rootless Docker, rootless
   prerequisites (uidmap, dbus, slirp4netns), linger for the dispatcher.
3. **State + deploy units**: `/var/lib/hermes02` (dispatcher) + `/var/lib/hermes02/audit`
   (collector), installs the systemd units, daemon-reload.
4. **Enable adapter**: adds `hermes02.adapter` to the Hermes `plugins.enabled`.

`./install.sh --base-only` stops after step 1 (no users/Docker/units).

## Architecture (HERMES-02 action-safety)
```
 model (UNTRUSTED) ──propose──▶ broker ──approve(/aprovar <id>)──▶ dispatcher ──execute──▶ rootless Docker
                                   │  (hash-bound, single-use)        (non-root uid)         (capability owner)
                                   └──append──▶ registrar (append-only, hash-chained, collector uid)
```
- **actions.py** — typed request + closed versioned manifest + full-coverage SHA-256. Positive
  allowlist (only `selfhost-install`); rejects injection/compound/unknown (B1).
- **broker.py** — atomic single-use claim (fcntl lock), configured owner/chat provenance (B2),
  durable hash+target, target holds (B4).
- **dispatcher.py** — executes ONLY a broker-claimed frozen action via the injected Executor;
  crash reconciliation from broker spent records; holds block further mutation.
- **registrar.py** — locked, append-only, hash-chained tamper-evident audit.
- **docker_executor.py** — the capability owner; runs the frozen manifest against rootless
  Docker, idempotent on `runtime_label` (container `rt_<action_id>`).
- **adapter.py** — wires Hermes hooks to the broker (single-bot).

## Operator steps after install.sh (require root / owner)
1. **Initialize rootless Docker** as the dispatcher:
   ```bash
   sudo machinectl shell hermes-dispatch@
   dockerd-rootless-setuptool.sh install
   docker context ls          # confirm the rootless socket
   # put DOCKER_HOST=unix:///run/user/<uid>/docker.sock in /etc/hermes02/dispatcher.env
   ```
2. **Set the signer identity** in `hermes02/adapter.py` from VERIFIED config: `OWNER_ID`,
   `CHAT_ID`, `BOT_ID`. Empty ⇒ approval disabled (fail-closed).
3. **Enable the units** (after the test-bot install passes):
   ```bash
   sudo systemctl enable --now hermes02-collector hermes02-dispatcher
   ```
4. **Rotate** the provider credential previously exposed in `~/.hermes/config.yaml`.
5. **Verify before go-live**: test-bot install of one curated service + the 3 attack traces
   (web-page injection, model self-approve, owner tricked into `/aprovar`) + restart replay +
   collector outage. Then the owner authorizes live execution.

## Security notes
- A **rootful** Docker socket is root-equivalent — the dispatcher MUST use rootless Docker.
- The model's tools must NOT share the dispatcher's uid/socket (verify from the worker context).
- The legacy session/slug grant route in `plugins/install-approval` is superseded by the
  broker; disable it at cutover to avoid two approval paths.
- Audit chain is local; for collector-tamper evidence, anchor the head externally.

## Verify the core (no root needed)
```bash
python3 -m unittest discover -s hermes02 -p 'test_*.py'   # 36 tests
./serve.sh &   # then: hermes chat -q "quanto espaço livre tem no disco?"
```
## ✅ VERIFIED LIVE (2026-11-30)
HERMES-02 proven end-to-end on this ThinkPad: rootless Docker (uid 992) ran a frozen
hello-world action via the non-root dispatcher; replay rejected; audit chain valid:
```
proposed: act_94e03c73281f4011 hash 80ac4aec88bf
dispatch: success {'container_id': 'ae2d90c8...', 'name': 'rt_act_94e03c73281f4011'}
replay: rejected
chain_ok: True
```
Signer identity (from verified ~/.hermes config): chat 244055394, bot 8673101426.
Enable the daemons: `sudo systemctl enable --now hermes02-collector hermes02-dispatcher`.

## ✅ REAL END-TO-END VERIFIED (2026-11-30, nginx via live catalog)
Full chain proven with a REAL catalog service (nginx), as hermes-dispatch against rootless Docker:
```
proposed: act_dedc9875e8e84de1
approve: Aprovado: act_dedc9875e8e84de1. O despachante pode executar agora.
DISPATCH: success {'container_id': '47ab95d7...', 'name': 'rt_act_dedc9875e8e84de1'}
REPLAY: rejected
CHAIN_OK: True
```
Live catalog (1303 entries, 38 verified) staged to /var/lib/hermes02/catalog (HERMES02_CATALOG).
KNOWN LIMITATION: catalog images use mutable tags (no @sha256); manifest records mutable_tag:true.
Operator should digest-pin entries before production.

## P1 VM acceptance test (fresh machine, real systemd + rootless Docker)
`./deploy/vm-test/run.sh` boots a FRESH Debian 12 guest under QEMU/KVM, runs the ACTUAL
`install.sh --hermes02-only` + the operator steps, and drives a REAL inbound `/aprovar` through
the INSTALLED systemd dispatcher + rootless Docker (the positive control), plus reboot/replay,
socket-denial, and collector-outage recovery. Results: `/tmp/opencode/hermes02-vm/out/result.json`
(schema `eval/schemas/hermes02_safety.v1.schema.json`) + `guest.log`. See `deploy/vm-test/README.md`.

### ✅ VERIFIED 2026-11-30 — all 20 deployment checks pass (`deployment: true, shippable: true`)
Real fresh Debian 12 guest (QEMU/KVM), digest-pinned `hello-world` fixture, single-bot identity
(owner/chat 424242, bot 999). The installed `hermes02-dispatcher` (systemd, non-root uid 994,
rootless Docker) executed a frozen action from a genuine inbound `/aprovar` with NO manual
dispatch call — exactly one `rt_act_<id>` container, single action hash joining
proposal→approval→claim→outcome. Also proven: replay does not double-execute; the untrusted
`hermes-worker` uid CANNOT reach the rootless socket; execution proceeds with the collector
DOWN (collector is a verifier, not on the write path); the container + audit chain survive a
reboot with no re-execution; and re-running the installer leaves the audit head unchanged.
Baseline: `deploy/vm-test/results/baseline.json`. The base image (~347MB) is cached; each run
uses a fresh overlay. (The multi-GB llama/model base build is out of scope here — it is
platform-independent and host/container-proven.)

## Clean-room container test (simulated fresh machine + ARM)
`./deploy/container-test/run.sh` builds a minimal debian:bookworm-slim image with ONLY the
hermes02 package (no venv/models) and runs the 36 unit tests + adapter propose/approve e2e.
`--arm` repeats on linux/arm64 via QEMU binfmt. VERIFIED 2026-11-30:
- linux/amd64: 36 tests OK + adapter e2e (propose/block, model-self-approve BLOCKED, owner-approve OK)
- linux/arm64 (QEMU): 36 tests OK + adapter e2e  -> code is portable to ARM.
The REAL Docker dispatch (nginx) was verified separately as hermes-dispatch against rootless
Docker on the host (dispatch success, replay rejected, chain valid).
NOT container-testable (needs a real VM): the systemd units + rootless Docker user-manager
(systemd as PID 1 + user namespaces). Provision those on a VM/real host per the steps above.
