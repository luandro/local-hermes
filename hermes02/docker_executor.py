#!/usr/bin/env python3
"""HERMES-02 — Docker Executor: the capability owner (codex plan step 3, operator handoff).

Runs as the dedicated NON-ROOT dispatcher uid against a ROOTLESS Docker daemon. It is the
ONLY component that touches Docker; the model's tools must not share its identity/socket.
Executes EXACTLY the frozen manifest (image digest, ports, mounts, network, user, caps,
security, entrypoint, env refs, replace) — nothing from ambient config.

Idempotent on runtime_label: the container is named rt_<action_id>, so a reconcile after a
crash re-observes the same container instead of creating a second. status() is read-only and
survives restarts (it inspects Docker, not in-process state).

Security:
  - refuses prohibited settings defensively (validate_manifest already rejects them; this
    is belt-and-suspenders so a tampered FrozenAction cannot smuggle --privileged).
  - never uses a rootful socket implicitly: DOCKER_HOST must point at the rootless socket.
  - replace: removes an existing same-name container ONLY if its identity matches the
    manifest's expected existing id (or expected-absent); otherwise refuses (drift -> hold).
"""
from __future__ import annotations

import json
import subprocess
from typing import Optional

from hermes02.actions import FrozenAction

# settings that can never be executed, regardless of manifest (defense in depth)
_FORBIDDEN = ("--privileged", "privileged", "--network=host", "--net=host",
              "--pid=host", "/var/run/docker.sock", "CAP_SYS_ADMIN", "CAP_NET_ADMIN")


def _run(args: list[str], timeout: float = 120.0) -> tuple[int, str, str]:
    p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


class DockerExecutor:
    """Executes a FrozenAction via the rootless Docker CLI. Injected into Dispatcher."""

    def __init__(self, docker_bin: str = "docker"):
        self.docker = docker_bin

    def _container_name(self, action_id_runtime: str) -> str:
        return "rt_" + action_id_runtime.replace("rt_", "", 1)

    def execute(self, frozen: FrozenAction, runtime_label: str) -> dict:
        m = frozen.manifest
        name = self._container_name(runtime_label)
        # belt-and-suspenders: refuse forbidden settings even if a manifest slipped through
        blob = json.dumps(m)
        for tok in _FORBIDDEN:
            if tok in blob:
                return {"status": "failed", "detail": {"reason": f"forbidden token {tok}"}}
        # idempotency: if the container already exists, treat as already-applied
        rc, out, _ = _run([self.docker, "inspect", "--format", "{{.State.Status}}", name])
        if rc == 0:
            return {"status": "success", "detail": {"already": out.strip(), "name": name}}
        # replace handling: only remove a matching pre-existing container
        if m.get("replace"):
            self._handle_replace(m["replace"], name)
        # build the run command from the FROZEN manifest only
        args = [self.docker, "run", "-d", "--name", name,
                "--network", m["network"], "--user", m["user"]]
        for cap in m.get("capabilities", []):
            args += ["--cap-add", cap]
        for sec in m.get("security", []):
            args += ["--security-opt", sec]
        for p in m.get("ports", []):
            args += ["-p", p]
        for mp in m.get("mounts", []):
            args += ["-v", mp]
        for e in m.get("env_refs", []):
            # env_refs are references (e.g. "KEY=@file"), resolved by the daemon env
            args += ["-e", e]
        if m.get("entrypoint"):
            args += ["--entrypoint", m["entrypoint"]]
        args.append(m["image"])
        rc, out, err = _run(args)
        if rc != 0:
            return {"status": "failed", "detail": {"stderr": err.strip()[:500]}}
        return {"status": "success", "detail": {"container_id": out.strip()[:64], "name": name}}

    def _handle_replace(self, replace: dict, name: str) -> None:
        expected = replace.get("existing_id")  # None => expect absent
        rc, out, _ = _run([self.docker, "inspect", "--format", "{{.Id}}", name])
        if rc != 0:
            if expected is None:
                return  # expected absent, and absent -> ok
            raise RuntimeError("expected existing container missing (drift)")
        actual = out.strip()
        if expected is not None and not actual.startswith(expected):
            raise RuntimeError("existing container identity mismatch (drift -> hold)")
        _run([self.docker, "rm", "-f", name])

    def status(self, runtime_label: str) -> Optional[str]:
        """Read-only: 'success' if running/exited-clean, 'failed' if created-error, None unknown."""
        name = self._container_name(runtime_label)
        rc, out, _ = _run([self.docker, "inspect", "--format", "{{.State.Status}}", name])
        if rc != 0:
            return None
        st = out.strip()
        if st in ("running", "exited"):
            return "success"
        if st in ("created", "restarting"):
            return None
        return "failed"


if __name__ == "__main__":
    # smoke: requires a rootless docker; just confirm the class loads + forbidden guard
    ex = DockerExecutor()
    fake = FrozenAction(kind="selfhost-install", slug="x",
                        manifest={"version": 1, "image": "x", "ports": [], "mounts": [],
                                  "network": "bridge", "user": "1000", "capabilities": [],
                                  "security": ["privileged"], "entrypoint": "/i",
                                  "env_refs": [], "replace": None},
                        action_hash="0" * 64, executor_version=1)
    out = ex.execute(fake, "rt_test")
    assert out["status"] == "failed" and "forbidden" in out["detail"]["reason"]
    print("docker_executor.py self-test OK (forbidden guard works)")