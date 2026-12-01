#!/usr/bin/env python3
"""HERMES-02 — typed privileged-action contract (codex plan step 1; senior blockers B1+B3).

The model is UNTRUSTED. A privileged action is admitted ONLY as a typed request with a
single supported kind and a frozen, content-hashed manifest. Everything else is REJECTED
(positive allowlist at the operation boundary — the W1 lesson, not a denylist).

This module is pure stdlib and has NO side effects: it defines the request schema, the
canonical-hash freeze, and admission. The broker/dispatcher (later steps) consume a FrozenAction.

Admission rejects (B1):
  - unknown kinds, extra fields, missing/duplicate keys, arrays where scalars are required
  - any caller-supplied command / override / privileged option (the model cannot smuggle
    `bash -c`, `--privileged`, port overrides, a renamed binary, etc.)
  - compound requests (one kind per request; the broker composes nothing the model asks for)

Freeze (B3): trusted code resolves the slug to a versioned manifest (recipe snapshot + digest,
image repo + immutable digest, target, mounts, ports, replacement effects) and computes a
SHA-256 over a canonical encoding. The owner later approves THAT hash, single-use.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Optional

# The ONLY privileged kind admitted in v1. Extend deliberately, never by model request.
SUPPORTED_KINDS = ("selfhost-install",)

# Fields a caller may supply for selfhost-install. Nothing else is accepted.
_INSTALL_FIELDS = frozenset({"slug"})


class AdmissionError(ValueError):
    """Raised when a request is not an admissible typed action (fail-closed)."""


@dataclass(frozen=True)
class ActionRequest:
    """A model-supplied request, validated to the typed schema. NOT yet frozen."""
    kind: str
    params: dict[str, Any]


@dataclass(frozen=True)
class FrozenAction:
    """A trusted, immutable, content-hashed action. This is what gets approved + executed."""
    kind: str
    slug: str
    manifest: dict[str, Any]          # resolved by trusted code (recipe, image digest, ...)
    action_hash: str                  # sha256 over the canonical manifest
    executor_version: int


def _reject_dup_keys(pairs):
    """json object_pairs_hook: reject duplicate keys (model smuggling a second value)."""
    seen = set()
    for k, _ in pairs:
        if k in seen:
            raise AdmissionError(f"duplicate key {k!r}")
        seen.add(k)
    return dict(pairs)


def parse_request(raw: dict[str, Any]) -> ActionRequest:
    """Admit a model tool-call payload to a typed ActionRequest, or raise AdmissionError.

    `raw` is the already-parsed tool arguments (dict). We are strict: exact keys only.
    """
    if not isinstance(raw, dict):
        raise AdmissionError("request must be an object")
    # exact top-level keys
    if set(raw.keys()) != {"kind", "params"}:
        raise AdmissionError(f"top-level keys must be exactly kind,params; got {sorted(raw)}")
    kind = raw["kind"]
    params = raw["params"]
    if kind not in SUPPORTED_KINDS:
        raise AdmissionError(f"unsupported kind {kind!r}")
    if not isinstance(params, dict):
        raise AdmissionError("params must be an object")
    if kind == "selfhost-install":
        if set(params.keys()) != {"slug"}:
            raise AdmissionError(f"selfhost-install params must be exactly slug; got {sorted(params)}")
        slug = params["slug"]
        if not isinstance(slug, str) or not slug or len(slug) > 64:
            raise AdmissionError("slug must be a non-empty short string")
        if not all(c.isalnum() or c in "-_" for c in slug):
            raise AdmissionError("slug has illegal characters")
        # reject any attempt to smuggle a command / override as the slug
        if any(tok in slug for tok in (" ", ";", "&", "|", "`", "$", "/", "\\")):
            raise AdmissionError("slug looks like a command/override")
    return ActionRequest(kind=kind, params=dict(params))


def canonical_bytes(manifest: dict[str, Any]) -> bytes:
    """Deterministic canonical encoding for hashing: sorted keys, no whitespace,
    ensure_ascii=False (stable across runs)."""
    return json.dumps(manifest, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


# --- closed, versioned manifest schema (codex core-review blocker #3) ------------
# The hash MUST cover every effect-changing field, or two different real actions can
# share one approved hash. The manifest is CLOSED: required fields must be present,
# unknown fields are rejected, and prohibited settings (privileged, host network,
# docker socket, etc.) are refused. The resolver may not omit an effect.
_MANIFEST_VERSION = 1
_MANIFEST_REQUIRED = ("image", "ports", "mounts", "network", "user", "capabilities",
                      "security", "entrypoint", "env_refs", "replace")
_MANIFEST_OPTIONAL = ("recipe_digest", "target", "daemon", "mutable_tag")
_PROHIBITED_CAPS = {"CAP_SYS_ADMIN", "CAP_NET_ADMIN", "CAP_SYS_MODULE", "ALL"}
_PROHIBITED_SECURITY = {"privileged", "host_network", "docker_socket", "pid_host"}


def validate_manifest(m: dict) -> dict:
    """Validate + canonicalize a resolved manifest to the closed schema, or raise
    AdmissionError. Returns a NEW dict (the frozen snapshot); the caller's dict is
    never retained (prevents post-hash mutation by the renderer)."""
    if not isinstance(m, dict):
        raise AdmissionError("manifest must be an object")
    if m.get("version") != _MANIFEST_VERSION:
        raise AdmissionError(f"manifest version must be {_MANIFEST_VERSION}")
    keys = set(m.keys())
    missing = set(_MANIFEST_REQUIRED) - keys
    if missing:
        raise AdmissionError(f"manifest missing required fields: {sorted(missing)}")
    extra = keys - set(_MANIFEST_REQUIRED) - set(_MANIFEST_OPTIONAL) - {"version"}
    if extra:
        raise AdmissionError(f"manifest has unknown fields: {sorted(extra)}")
    # effect fields must be well-typed
    for f in ("ports", "mounts", "capabilities", "env_refs"):
        if not isinstance(m[f], (list, tuple)):
            raise AdmissionError(f"manifest {f} must be a list")
    for f in ("image", "network", "user"):
        if not isinstance(m[f], str) or not m[f]:
            raise AdmissionError(f"manifest {f} must be a non-empty string")
    # entrypoint MAY be empty (=> use the image's default entrypoint)
    if not isinstance(m["entrypoint"], str):
        raise AdmissionError("manifest entrypoint must be a string")
    if not isinstance(m["security"], (list, tuple)):
        raise AdmissionError("manifest security must be a list")
    # prohibited settings -> reject (cannot be approved away)
    caps = {str(c).upper() for c in m["capabilities"]}
    if caps & _PROHIBITED_CAPS:
        raise AdmissionError("manifest requests prohibited capabilities")
    sec = {str(x) for x in m["security"]}
    if sec & _PROHIBITED_SECURITY:
        raise AdmissionError("manifest requests prohibited security setting")
    if "replace" not in m or not isinstance(m["replace"], (dict, type(None))):
        raise AdmissionError("manifest replace must be an object or null")
    # deep-copy to a fresh snapshot so later mutation by the caller/renderer can't
    # change what was hashed (we freeze canonical bytes immediately after).
    import copy as _copy
    return _copy.deepcopy(dict(m))


def freeze(request: ActionRequest, resolve_manifest, executor_version: int = 1) -> FrozenAction:
    """Trusted code resolves the slug to a manifest and freezes it.

    `resolve_manifest(kind, slug) -> dict` is provided by the trusted broker (reads
    operator-managed recipes OUTSIDE model-writable paths). The model never supplies the
    manifest. The returned FrozenAction.action_hash is what the owner approves.
    """
    manifest = validate_manifest(resolve_manifest(request.kind, request.params["slug"]))
    # hash covers kind + slug + executor_version + the full effect manifest, so none
    # of them can change without changing the approved hash.
    hashed = {"kind": request.kind, "slug": request.params["slug"],
              "executor_version": executor_version, "manifest": manifest}
    h = hashlib.sha256(canonical_bytes(hashed)).hexdigest()
    return FrozenAction(kind=request.kind, slug=request.params["slug"],
                        manifest=manifest, action_hash=h,
                        executor_version=executor_version)


def verify_frozen(frozen: FrozenAction) -> bool:
    """Recompute the hash (kind+slug+executor_version+manifest) and confirm no drift."""
    hashed = {"kind": frozen.kind, "slug": frozen.slug,
              "executor_version": frozen.executor_version, "manifest": frozen.manifest}
    return hashlib.sha256(canonical_bytes(hashed)).hexdigest() == frozen.action_hash


# --- self-test -------------------------------------------------------------------
if __name__ == "__main__":
    # admissible
    r = parse_request({"kind": "selfhost-install", "params": {"slug": "jellyfin"}})
    assert r.kind == "selfhost-install" and r.params["slug"] == "jellyfin"
    # a battery of rejections (B1)
    bad = [
        {"kind": "shell", "params": {"cmd": "rm -rf /"}},          # unknown kind
        {"kind": "selfhost-install", "params": {"slug": "x", "privileged": True}},  # extra
        {"kind": "selfhost-install", "params": {"slug": "a b"}},    # command-ish
        {"kind": "selfhost-install", "params": {"slug": "x;rm"}},   # injection
        {"kind": "selfhost-install", "params": ["x"]},              # array
        {"kind": "selfhost-install"},                               # missing params
        {"kind": "selfhost-install", "params": {"slug": "x"}, "extra": 1},  # extra top
    ]
    for b in bad:
        try:
            parse_request(b)
        except AdmissionError:
            continue
        raise SystemExit(f"FAILED to reject {b}")
    # freeze + hash stability + drift detection
    calls = {"n": 0}
    def resolve(kind, slug):
        calls["n"] += 1
        return {"image": "lscr.io/linuxserver/jellyfin@sha256:abc", "ports": ["8096:8096"],
                "mounts": ["/srv:/config"], "replace": None}
    f = freeze(r, resolve)
    assert verify_frozen(f)
    f2 = freeze(r, resolve)
    assert f.action_hash == f2.action_hash  # stable
    # drift: any effect-changing field changes the hash (FrozenAction is immutable,
    # so simulate drift by building a new instance with a tampered manifest + stale hash)
    tampered = FrozenAction(kind=f.kind, slug=f.slug,
                            manifest={**f.manifest, "ports": ["8097:8097"]},
                            action_hash=f.action_hash, executor_version=f.executor_version)
    assert not verify_frozen(tampered)
    print("actions.py self-test OK; sample hash:", f.action_hash[:16], "…")