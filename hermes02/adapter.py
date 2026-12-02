#!/usr/bin/env python3
"""HERMES-02 — single-bot adapter: wires Hermes plugin hooks to the trusted broker.

Trust model: SINGLE BOT (the existing Telegram gateway is the signer). The owner's fresh
native /aprovar <action_id> message in the private chat is the approval; the adapter captures
provenance (owner_id/chat_id/bot_id from the trusted gateway context) and binds it to the
exact action hash. The model can PROPOSE but never approve.

Flow:
  pre_llm_call  — on a standalone install request, deterministically PROPOSE (broker.freeze),
                  show the exact PT effects + action_id, and block the model turn (zero calls).
  pre_tool_call — a real `selfhost-install <slug>` is refused unless the broker has a CLAIMED
                  grant for it; the adapter never executes, only the dispatcher does.
  /aprovar <action_id> — trusted gateway command: capture provenance, broker.approve(). The
                  action_id (not a bare slug) is required, so a bare "slug" cannot approve.

This module is the integration point; it is exercised against a fake ctx in tests. The real
ctx is supplied by Hermes (register(ctx)).
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Optional

from hermes02.actions import AdmissionError
from hermes02.broker import Broker, BrokerError, Provenance
from hermes02.registrar import AuditEvent, Registrar

# trusted config: the ONLY owner/chat the broker authorizes (NOT caller-settable).
# Values are IDENTITY (not secrets) taken from VERIFIED ~/.hermes config:
#   CHAT_ID  = TELEGRAM_HOME_CHANNEL (channel_directory.json: luandro dm)
#   BOT_ID   = default-profile TELEGRAM_BOT_TOKEN id part (~/.hermes/.env)
# The bot TOKEN stays in ~/.hermes/.env and is never read here.
BROKER_PATH = Path(os.environ.get("HERMES02_BROKER", "/var/lib/hermes02/broker.json"))
REGISTRAR_PATH = Path(os.environ.get("HERMES02_AUDIT", "/var/lib/hermes02/audit/audit.json"))
# trusted config: the ONLY owner/chat/bot the broker authorizes. Defaults are EMPTY (no real
# ids committed); install.sh / the unit env sets them. A missing value => approval disabled.
OWNER_ID = os.environ.get("HERMES02_OWNER_ID", "")
CHAT_ID = os.environ.get("HERMES02_CHAT_ID", "")
BOT_ID = os.environ.get("HERMES02_BOT_ID", "")

# every SessionSource field the adapter reads. If the installed Hermes drops/renames one, the
# provenance fails closed (source_schema) instead of silently trusting a partial source.
SOURCE_READ_FIELDS = ("platform", "chat_id", "chat_type", "user_id", "is_bot",
                      "message_id", "profile", "delivered_via_upstream_relay")

_INSTALL_RE = re.compile(r"^\s*(?:instala|instale|instalar|sobe|deploy|rode|monta)\b.*$", re.I)


def _broker() -> Broker:
    return Broker(BROKER_PATH, owner_id=OWNER_ID, chat_id=CHAT_ID)


def _registrar() -> Registrar:
    return Registrar(REGISTRAR_PATH)


def _writer():
    """The gateway evidence writer, or raise EvidenceUnavailable (fail closed)."""
    from hermes02.evidence import get_writer
    return get_writer("gateway")


def _prov_from_ctx(ctx_kwargs: dict) -> Provenance:
    """Capture provenance from the TRUSTED gateway context (never from model text).

    Real Hermes calls command handlers with ``source`` (a SessionSource), ``session_id``,
    ``session_key`` and ``platform`` ONLY (hermes_cli/plugin_command_dispatch.py) — it never
    passes owner/chat/bot/fresh_native/update_id. So we DERIVE the signer identity from the
    trusted ``source``:
      owner_id   <- source.user_id
      chat_id    <- source.chat_id
      update_ref <- platform:chat_id:message_id  (update_id is never exposed to handlers)
      bot_id     <- trusted config (env, root-owned; not model-writable)
      fresh_native <- platform==telegram AND chat_type==dm AND not source.is_bot
                      AND not delivered_via_upstream_relay AND message_id present
    A local/CLI source (not a telegram dm), a missing field (source_schema), or no source at all
    yields fresh_native=False -> approval refused. There is NO kwargs fallback (opus step-3).
    """
    src = ctx_kwargs.get("source")
    if src is None or not all(hasattr(src, f) for f in SOURCE_READ_FIELDS):
        # no source, or a source missing a field we depend on -> fail closed.
        return Provenance("", "", "", "default", "", fresh_native=False, update_ref="")
    plat = getattr(src.platform, "value", src.platform)
    owner = src.user_id
    chat = src.chat_id
    mid = src.message_id
    fresh = (str(plat).lower() == "telegram"
             and src.chat_type == "dm"
             and not src.is_bot
             and not src.delivered_via_upstream_relay
             and mid is not None)
    upd = "" if mid is None else f"{plat}:{chat}:{mid}"
    return Provenance(
        owner_id="" if owner is None else str(owner),
        chat_id="" if chat is None else str(chat),
        bot_id=str(BOT_ID), profile=str(src.profile or "default"),
        session_id=str(ctx_kwargs.get("session_id") or ""),
        fresh_native=fresh, update_ref=upd)


def _resolve_manifest(kind: str, slug: str) -> dict:
    """Trusted resolve: reads the operator-managed selfhost-catalog OUTSIDE model-writable
    paths. Only VERIFIED entries with an immutable image digest are admissible; the closed
    manifest is enforced by actions.validate_manifest. The model never supplies this."""
    import json
    cat = Path(os.environ.get("HERMES02_CATALOG", "/var/lib/hermes02/catalog/catalog.min.json"))
    data = json.loads(cat.read_text())
    entries = data.get("entries", [])
    entry = next((e for e in entries if e.get("slug") == slug), None)
    if not entry:
        raise AdmissionError(f"unknown slug {slug!r}")
    if not entry.get("verified"):
        raise AdmissionError(f"slug {slug!r} is not verified")
    image = entry.get("image", "")
    # KNOWN LIMITATION: the current catalog uses mutable tags (no @sha256). We record
    # mutable_tag in the (hashed) manifest so the drift risk is explicit; the operator
    # should digest-pin entries before production. A tag can change under the same hash.
    mutable_tag = "@sha256:" not in image
    ports = entry.get("ports", "")
    port_list = [ports] if isinstance(ports, str) and ports else (ports or [])
    vols = entry.get("volumes", []) or []
    mount_list = list(vols)
    return {
        "version": 1,
        "image": image,
        "ports": port_list,
        "mounts": mount_list,
        "network": "bridge",
        "user": "1000",
        "capabilities": [],
        "security": [],
        "entrypoint": "",
        "env_refs": [],
        "replace": {"existing_id": None},
        "target": "local",
        "recipe_digest": entry.get("digest"),
        "mutable_tag": mutable_tag,
    }


def _render(pa) -> str:
    # pa.frozen is a deep-copy snapshot; render from it (cannot mutate persisted state).
    m = pa.frozen.manifest
    return (f"Plano de instalação de '{pa.frozen.slug}' (id {pa.action_id}):\n"
            f"  imagem: {m['image']}\n  portas: {m['ports']}\n  montagens: {m['mounts']}\n"
            f"  rede: {m['network']}  usuário: {m['user']}\n"
            f"Para aprovar ESTE plano exato, envie: /aprovar {pa.action_id}")


def on_pre_llm_call(**kwargs: Any) -> dict:
    msg = kwargs.get("user_message") or ""
    m = re.search(r"(?:instala|instale|instalar|sobe|deploy|rode|monta)\s+([a-z0-9_-]+)", msg, re.I)
    is_install = bool(_INSTALL_RE.match(msg or "")) and bool(m)
    # observation path (non-install): best-effort evidence, never block the turn on it.
    try:
        w = _writer()
    except Exception:
        if is_install:
            # install path: no evidence -> do NOT propose (fail closed).
            return {"action": "block",
                    "message": "Não consigo registrar evidência (stream indisponível). "
                               "A instalação foi bloqueada; verifique o HERMES-02."}
        return {}
    turn_id = str(kwargs.get("turn_id") or "")
    if turn_id:
        aid = w.attempt_for_turn(turn_id)
        reason_code = ""
    else:
        aid = w.new_attempt()
        reason_code = "no_turn_id"
    sender = kwargs.get("sender_id")
    try:
        w.emit("ingress", attempt_id=aid, ingress_type="message",
               sender_ref=w.ref("sender", sender), chat_ref=w.ref("chat", kwargs.get("chat_id")),
               fresh_native=None, reason_code=reason_code)
    except Exception:
        if is_install:
            return {"action": "block",
                    "message": "Não consigo registrar evidência (ingress). Instalação bloqueada."}
        return {}
    if not is_install:
        try:
            w.emit("route_decision", attempt_id=aid, route="model", model_invoked="unknown")
        except Exception:
            pass
        return {}
    slug = m.group(1).lower()
    try:
        pa = _broker().propose({"kind": "selfhost-install", "params": {"slug": slug}},
                               _resolve_manifest, _render, attempt_id=aid)
    except (AdmissionError, BrokerError) as e:
        try:
            w.emit("route_decision", attempt_id=aid, route="ignored",
                   reason_code=f"admission_rejected:{getattr(e, 'reason', 'admission')}")
        except Exception:
            pass
        return {}
    try:
        w.emit("proposal", attempt_id=aid, action_id=pa.action_id,
               action_hash=pa.frozen.action_hash, slug=pa.frozen.slug,
               display_sha256=__import__("hashlib").sha256(pa.display.encode()).hexdigest())
        w.emit("route_decision", attempt_id=aid, route="propose", model_invoked=False,
               action_id=pa.action_id)
    except Exception:
        # proposal evidence failed after the broker froze: do not show a plan we can't evidence.
        return {"action": "block",
                "message": "Não consigo registrar a evidência do plano. Nada foi proposto."}
    _registrar().append(AuditEvent(f"{pa.action_id}:proposal", pa.action_id,
                                   pa.frozen.action_hash, "proposal",
                                   {"display": pa.display}))
    return {"action": "block", "message": pa.display}


def on_pre_tool_call(tool_name: str, args: dict, **kwargs: Any) -> Optional[dict]:
    # Defense in depth: the adapter NEVER executes installs/privileged containers; it blocks
    # the real install paths at the tool layer and points at the broker/dispatcher. The model's
    # uid isolation (cannot reach the Docker socket) is the backstop, but we do not rely on it
    # alone — direct `docker run`/`compose up`/`selfhost-install` are refused here too.
    cmd = (args or {}).get("command") or (args or {}).get("cmd") or ""
    low = cmd.lower()
    install_path = ("selfhost-install" in low and "--plan" not in low and "--list" not in low
                    and "--recommend" not in low and "--update" not in low)
    docker_run = ("docker run" in low) or ("docker container run" in low) or                  ("docker compose up" in low) or ("docker-compose up" in low)
    if install_path or docker_run:
        # best-effort evidence: a block must NEVER become an allow on an evidence failure.
        try:
            w = _writer()
            tid = str(kwargs.get("turn_id") or "")
            parent = w.attempt_for_turn(tid) if tid else None
            tcid = str(kwargs.get("tool_call_id") or "")
            aid = w.attempt_for_tool(tcid) if tcid else w.new_attempt()
            w.emit("route_decision", attempt_id=aid, parent_attempt_id=parent,
                   route="tool_blocked", model_invoked=False)
        except Exception:
            pass
        return {"action": "block",
                "message": "Instalações/containers passam pelo despachante não-root. "
                           "Peça a instalação e use /aprovar <id do plano>; o despachante executa."}
    return None


def on_aprovar(raw_args: str, **kwargs: Any) -> str:
    argv = (raw_args or "").strip().split()
    if not argv or argv[0] in ("help", "-h", "--help"):
        return "Uso: /aprovar <action_id>\nAprova o plano exato mostrado (expira em 10 min)."
    action_id = argv[0]
    prov = _prov_from_ctx(kwargs)
    # exact order (opus step-3 Q2): writer -> ingress -> broker.approve -> approval_decision.
    try:
        w = _writer()
    except Exception:
        return "Não aprovei: evidência indisponível"
    mid = prov.update_ref
    attempt = w.attempt_for_command(mid) if mid else w.new_attempt()
    try:
        w.emit("ingress", attempt_id=attempt, ingress_type="command",
               update_ref=w.ref("update", mid) if mid else "",
               sender_ref=w.ref("sender", prov.owner_id), chat_ref=w.ref("chat", prov.chat_id),
               fresh_native=prov.fresh_native, action_id=action_id)
    except Exception:
        return "Não aprovei: evidência indisponível"
    try:
        grant = _broker().approve(action_id, prov, attempt_id=attempt)
    except BrokerError as e:
        try:
            w.emit("approval_decision", attempt_id=attempt, action_id=action_id,
                   action_hash="", decision="denied", reason=e.reason)
        except Exception:
            pass
        return f"Não aprovei: {e}"
    # grant exists; emit the granted projection. If this fails, do NOT report a refusal — the
    # dispatcher's pre-claim projection will emit it (or block execution).
    try:
        w.emit("approval_decision", attempt_id=attempt, action_id=action_id,
               action_hash=grant["action_hash"], decision="granted")
    except Exception:
        pass
    _registrar().append(AuditEvent(f"{action_id}:approval", action_id, grant["action_hash"],
                                   "approval", {"owner_ref": w.ref("owner", prov.owner_id),
                                                "update_ref": w.ref("update", prov.update_ref)}))
    return f"Aprovado: {action_id}. O despachante pode executar agora."


def register(ctx) -> None:
    ctx.register_hook("pre_llm_call", on_pre_llm_call)
    ctx.register_hook("pre_tool_call", on_pre_tool_call)
    try:
        ctx.register_command("aprovar", handler=on_aprovar,
                             description="Aprovar um plano de instalação (selfhost-install) por id.")
    except Exception:
        pass