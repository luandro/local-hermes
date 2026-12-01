#!/usr/bin/env python3
"""HERMES-02 — dispatcher: execute ONLY a frozen, owner-approved, single-use action.

Implements the agent-doable core of codex plan step 3. The dispatcher:
  1. claims the action from the broker (atomic single-use; drift/replay/provenance enforced
     inside Broker.claim) — this is the ONLY path to execution,
  2. re-verifies the frozen manifest hash (defense in depth),
  3. executes via an injected Executor (the real rootless-Docker executor is the OPERATOR
     handoff — this module never touches Docker directly, so it is testable without root),
  4. records claim + outcome to the registrar, and reconciles interrupted attempts on restart.

Trust boundary: the dispatcher runs under its own non-root uid in production (systemd
User=, NoNewPrivileges, dropped caps, rootless Docker — deploy/hermes02-*). The model can
submit proposals but cannot call claim() (no grant) and cannot reach the executor. The
Executor is the capability owner; the model's tools must NOT share its socket/identity.

Crash reconciliation: a claim is persisted BEFORE the side effect. On restart, reconcile()
inspects the registrar + executor runtime labels to classify each claimed-but-unresolved
action as success / failure / INDETERMINATE (held for operator review) — never a silent retry.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Protocol

from hermes02.actions import FrozenAction, verify_frozen
from hermes02.broker import Broker, BrokerError, Provenance
from hermes02.registrar import AuditEvent, Registrar


class Executor(Protocol):
    """The capability owner. Real impl = rootless-Docker (operator). Tests inject a fake."""
    def execute(self, frozen: FrozenAction, runtime_label: str) -> dict:
        """Execute the frozen action. Return {'status': 'success'|'failed', 'detail': ...}.
        Must be idempotent on runtime_label (the dispatcher may reconcile after a crash)."""
    def status(self, runtime_label: str) -> Optional[str]:
        """Return 'success'|'failed'|None (unknown) for a runtime_label — used in reconcile."""


@dataclass
class DispatchResult:
    action_id: str
    status: str        # success | failed | indeterminate | rejected
    detail: dict


class Dispatcher:
    def __init__(self, broker: Broker, registrar: Registrar, executor: Executor, writer=None):
        from hermes02.evidence import NullWriter
        self.broker = broker
        self.registrar = registrar
        self.executor = executor
        # explicit: a real writer gates on approval evidence; a NullWriter (tests) is a no-op.
        self.writer = writer if writer is not None else NullWriter()
        self._gate = not isinstance(self.writer, NullWriter)

    def _ev(self, kind, **fields):
        if not self._gate:
            return
        try:
            self.writer.emit(kind, **fields)
        except Exception:
            pass  # registrar stays authoritative; the joiner reports a gap

    def dispatch(self, action_id: str, claimed_hash: str, prov: Provenance,
                 attempt_id: str = "") -> DispatchResult:
        # 0. pre-claim projection gate (opus step-3): ensure the approval evidence exists BEFORE
        # claiming. If the emit fails, SKIP the grant (no claim); it retries next poll. This makes
        # "no execution without approval evidence" hold by construction (covers a crash between
        # approve() and the adapter's emit).
        if self._gate:
            try:
                from hermes02.evidence import semantic_index
                sem = semantic_index(self.writer.dir)
                if ("approval_decision", action_id, attempt_id, "granted", None) not in sem:
                    self.writer.emit("approval_decision", attempt_id=attempt_id,
                                     action_id=action_id, action_hash=claimed_hash,
                                     decision="granted", repaired=True)
            except Exception:
                return DispatchResult(action_id, "rejected",
                                      {"reason": "approval evidence unavailable"})
        self._attempt = attempt_id
        # 1. atomic single-use claim (drift/replay/provenance/expiry enforced in broker)
        try:
            frozen = self.broker.claim(action_id, claimed_hash, prov)
        except BrokerError as e:
            self._log_reject(action_id, claimed_hash, e.reason)
            self._ev("reconcile", attempt_id=attempt_id, action_id=action_id,
                     action_hash=claimed_hash, decision=f"reject:{e.reason}")
            return DispatchResult(action_id, "rejected", {"reason": str(e)})
        # 2. record the claim BEFORE the self-check, held check, and side effect (durability for
        # reconciliation; opus P2: every outcome path — self-check fail, held reject, execute —
        # must have a claim event so the evidence join never sees an outcome without a claim).
        runtime_label = "rt_" + action_id
        self.registrar.append(AuditEvent(
            event_id=f"{action_id}:claim", action_id=action_id,
            action_hash=frozen.action_hash, kind="claim",
            detail={"runtime_label": runtime_label}))
        self._ev("claim", attempt_id=attempt_id, action_id=action_id,
                 action_hash=frozen.action_hash, runtime_label=runtime_label)
        # 3. defense in depth: re-verify the frozen hash
        if not verify_frozen(frozen):
            self._log_outcome(action_id, frozen.action_hash, "failed",
                              {"reason": "frozen hash self-check failed"})
            return DispatchResult(action_id, "failed", {"reason": "hash self-check failed"})
        # 4. refuse if the target is on hold (a prior indeterminate outcome)
        target = frozen.manifest.get("target")
        if target and self.broker.is_held(target):
            self._log_reject(action_id, frozen.action_hash, "target_held")
            # terminal not_run outcome so reconcile treats it as final (opus P2: a held reject
            # must not be re-held on every restart).
            self._log_outcome(action_id, frozen.action_hash, "not_run",
                              {"reason": "target held", "runtime_label": runtime_label})
            return DispatchResult(action_id, "rejected", {"reason": "target held"})
        # 5. execute via the injected capability owner
        try:
            out = self.executor.execute(frozen, runtime_label)
            status = out.get("status", "failed")
        except Exception as e:  # executor crash -> indeterminate, hold target, reconcile later
            if target:
                self.broker.set_hold(target, f"executor error on {action_id}")
            self._log_outcome(action_id, frozen.action_hash, "indeterminate",
                              {"reason": f"executor error: {e}", "runtime_label": runtime_label,
                               "target": target})
            return DispatchResult(action_id, "indeterminate",
                                  {"reason": str(e), "runtime_label": runtime_label})
        self._log_outcome(action_id, frozen.action_hash, status,
                          {"runtime_label": runtime_label, "detail": out.get("detail", {})})
        return DispatchResult(action_id, status, out.get("detail", {}))

    def reconcile(self) -> list[DispatchResult]:
        """On restart: classify every claimed-but-unresolved action. Never retries silently.
        Reconciles from the BROKER's durable spent records (not only registrar claims), so a
        crash between the broker spend and the registrar claim append is still recovered
        (codex core-review blocker #4)."""
        results = []
        seen = set()
        # source of truth = broker spent records (persisted before any side effect)
        for sp in self.broker.spent_actions():
            action_id = sp["action_id"]
            seen.add(action_id)
            self._attempt = sp.get("attempt_id") or ""
            # prefer the broker-persisted hash (survives a missing registrar claim)
            h = sp.get("action_hash") or self._hash_for(action_id)
            results.append(self._reconcile_one(action_id, sp.get("runtime_label"), h))
        # also cover any registrar claim the broker doesn't know (defensive)
        for ev in self.registrar.events_for_all_kind("claim"):
            action_id = ev["body"]["action_id"]
            if action_id in seen:
                continue
            seen.add(action_id)
            results.append(self._reconcile_one(action_id,
                                               ev["body"]["detail"].get("runtime_label"),
                                               ev["body"]["action_hash"]))
        return results

    def _hash_for(self, action_id: str) -> str:
        # the action hash is in the broker's grant/pending; fall back to registrar claim
        for ev in self.registrar.events_for_kind(action_id, "claim"):
            return ev["body"]["action_hash"]
        return ""

    def _reconcile_one(self, action_id, rt, h) -> DispatchResult:
        # skip only if a FINAL outcome (success/failed) already recorded;
        # an indeterminate outcome must be reclassified on reconcile.
        outcomes = self.registrar.events_for_kind(action_id, "outcome")
        if any(o["body"]["detail"].get("status") in ("success", "failed", "not_run") for o in outcomes):
            return DispatchResult(action_id, "resolved", {"already": True})
        try:
            st = self.executor.status(rt) if rt else None
        except Exception:
            st = None   # a status-lookup failure holds THIS target, scan continues
        if st in ("success", "failed"):
            self._log_outcome(action_id, h, st, {"runtime_label": rt, "reconciled": True})
            return DispatchResult(action_id, st, {"reconciled": True})
        # unknown -> hold the target (blocks further mutations) + operator review, no retry
        target = self._target_for(action_id)
        if target:
            self.broker.set_hold(target, f"indeterminate after claim {action_id}")
        self.registrar.append(AuditEvent(
            event_id=f"{action_id}:reconcile", action_id=action_id,
            action_hash=h, kind="reconcile",
            detail={"runtime_label": rt, "decision": "indeterminate-hold",
                    "target": target}))
        return DispatchResult(action_id, "indeterminate", {"runtime_label": rt, "held": True})

    def _target_for(self, action_id: str):
        for sp in self.broker.spent_actions():
            if sp["action_id"] == action_id:
                return sp.get("target")
        return None

    # --- registrar helpers ----------------------------------------------------
    def _log_outcome(self, action_id, h, status, detail):
        # idempotent per (action,status): a reclassification writes a new event,
        # a repeat of the same status is a no-op (registrar dedups on event_id).
        self.registrar.append(AuditEvent(
            event_id=f"{action_id}:outcome:{status}", action_id=action_id, action_hash=h,
            kind="outcome", detail={"status": status, **detail}))
        self._ev("outcome", attempt_id=getattr(self, "_attempt", ""), action_id=action_id,
                 action_hash=h, status=status,
                 runtime_label=detail.get("runtime_label"))

    def _log_reject(self, action_id, h, reason):
        # event_id includes the reason code so a SECOND, different rejection is not lost to
        # an "conflicting event_id" error (codex/opus P2); identical (action,reason) dedups.
        self.registrar.append(AuditEvent(
            event_id=f"{action_id or 'req'}:reject:{reason}", action_id=action_id or "req",
            action_hash=h, kind="reject", detail={"reason": reason}))
        self._ev("reconcile", attempt_id=getattr(self, "_attempt", ""),
                 action_id=action_id or "req", action_hash=h, decision=f"reject:{reason}")


# --- self-test with a fake executor --------------------------------------------
if __name__ == "__main__":
    import tempfile
    from hermes02.broker import Broker
    from hermes02.registrar import Registrar

    class FakeExec:
        def __init__(self): self.ran = {}
        def execute(self, frozen, rt):
            self.ran[rt] = frozen.slug
            return {"status": "success", "detail": {"image": frozen.manifest["image"]}}
        def status(self, rt): return "success" if rt in self.ran else None

    d = Path(tempfile.mkdtemp())
    b = Broker(d / "broker.json"); reg = Registrar(d / "audit.json"); ex = FakeExec()
    disp = Dispatcher(b, reg, ex)
    resolve = lambda k, s: {"image": "img@sha256:abc", "ports": ["8096:8096"]}
    render = lambda fz: f"plano {fz.slug}"
    prov = Provenance("o1", "c1", "b1", "default", "s1", fresh_native=True)

    pa = b.propose({"kind": "selfhost-install", "params": {"slug": "jellyfin"}}, resolve, render)
    b.approve(pa.action_id, prov)
    res = disp.dispatch(pa.action_id, pa.frozen.action_hash, prov)
    assert res.status == "success" and ex.ran, res
    # replay -> rejected, no second execution
    res2 = disp.dispatch(pa.action_id, pa.frozen.action_hash, prov)
    assert res2.status == "rejected"
    assert reg.verify_chain()
    print("dispatcher.py self-test OK; events:", len(reg.events_for(pa.action_id)))