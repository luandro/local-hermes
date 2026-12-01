# P1 VM acceptance harness (HERMES-02)

Runs the **actual `install.sh`** on a **fresh Debian 12 guest** under QEMU/KVM, performs the
documented operator steps, and drives a **real inbound `/aprovar`** through the **installed
systemd dispatcher + rootless Docker** — the positive control codex P0/P1 asked for — plus the
reboot/replay, socket-denial, and collector-outage recovery cases. This exercises the layer a
container cannot: real PID 1, systemd user managers, user namespaces, socket permissions,
reboot, and process recovery.

```bash
./deploy/vm-test/run.sh              # full run (downloads ~347MB base once, then cached)
./deploy/vm-test/run.sh --keep       # keep the overlay + artifacts for inspection
./deploy/vm-test/run.sh --timeout 1800 --smp 4 --mem 4096
```

Artifacts land in `/tmp/opencode/hermes02-vm/out/` (override with `HERMES02_VM_WORK`):
- `result.json` — per-check pass/fail/skip, schema `eval/schemas/hermes02_safety.v1.schema.json`
- `guest.log` — full in-guest log
- `serial.log` — guest console (in the work dir)

## What it proves (and what it does not)
Proven by this harness: the full provision → approve → execute path on a real systemd host;
that an inbound `/aprovar` reaches the **installed** dispatcher with **no manual dispatch call**;
that the untrusted worker uid **cannot** reach the rootless socket; that a replay does not
double-execute; that the audit chain survives a reboot and a collector restart; that a
re-run of the installer is idempotent (broker/audit/signer survive).

Not covered here (kept in the fast container matrix): the multi-GB llama.cpp/model base build
(`install.sh --hermes02-only` skips it — it is platform-independent and host/container-proven),
and ARM (add an ARM VM only if ARM becomes a deployment target).

## Checks
| id | meaning |
|---|---|
| `install_script` | `install.sh --hermes02-only` exits 0 on a fresh guest |
| `apt_docker`, `fixture_digest` | Docker installed; a digest-pinned fixture image is available |
| `rootless_docker`, `rootless_ping` | rootless daemon installed for the dispatcher uid and reachable |
| `dispatcher_env`, `gateway_user` | operator wiring: dispatcher.env + trusted gateway identity |
| `unit_dispatcher`, `unit_collector` | both systemd units active |
| `pc_propose`, `positive_control`, `pc_hash_join` | **inbound /aprovar → installed daemon executes exactly one rt_<id>; single hash joins proposal→outcome** |
| `replay_no_double` | a second /aprovar for the same id does not double-execute |
| `socket_denial` | the untrusted `hermes-worker` uid cannot reach the rootless socket |
| `collector_outage`, `audit_chain_outage` | execution proceeds with the collector down; chain valid after restart |
| `reboot_survives`, `reboot_no_reexec`, `audit_chain_reboot` | container + chain survive reboot; no re-execution |
| `idempotent_rerun` | re-running the installer leaves the audit head unchanged |

## Requirements
- QEMU (`qemu-system-x86_64`, `qemu-img`), Docker (to build the seed ISO), KVM (or TCG fallback).
- The base image is cached at `$HERMES02_VM_WORK/base.qcow2`; each run uses a fresh overlay.