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
OWNER_ID = os.environ.get("HERMES02_OWNER_ID", "244055394")
CHAT_ID = os.environ.get("HERMES02_CHAT_ID", "244055394")
BOT_ID = os.environ.get("HERMES02_BOT_ID", "8673101426")

_INSTALL_RE = re.compile(r"^\s*(?:instala|instale|instalar|sobe|deploy|rode|monta)\b.*$", re.I)


def _broker() -> Broker:
    return Broker(BROKER_PATH, owner_id=OWNER_ID, chat_id=CHAT_ID)


def _registrar() -> Registrar:
    return Registrar(REGISTRAR_PATH)


def _prov_from_ctx(ctx_kwargs: dict) -> Provenance:
    """Capture provenance from the TRUSTED gateway context (never from model text).

    Real Hermes calls command handlers with ``source`` (a SessionSource), ``session_id``,
    ``session_key`` and ``platform`` ONLY (hermes_cli/plugin_command_dispatch.py) — it never
    passes owner/chat/bot/fresh_native/update_id. So we DERIVE the signer identity from the
    trusted ``source`` (opus P2 fix):
      owner_id   <- source.user_id
      chat_id    <- source.chat_id
      update_ref <- platform:chat_id:message_id  (update_id is never exposed to handlers)
      bot_id     <- trusted config (env, root-owned; not model-writable)
      fresh_native <- platform==telegram AND chat_type==dm AND not source.is_bot
    A local/CLI source (not a telegram dm) yields fresh_native=False -> approval refused. The
    explicit-kwargs path is kept ONLY for the VM/tests (which supply a native verdict directly).
    """
    src = ctx_kwargs.get("source")
    if src is not None and hasattr(src, "chat_id") and hasattr(src, "user_id"):
        plat = getattr(src, "platform", "")
        plat = getattr(plat, "value", plat)
        owner = getattr(src, "user_id", None)
        chat = getattr(src, "chat_id", None)
        mid = getattr(src, "message_id", None)
        # fail closed: a telegram dm from a real (non-bot, non-relay) message with a message id.
        # a missing message id, a relay-delivered message, a non-dm chat, or a missing chat_type
        # is NOT a fresh native owner message.
        fresh = (str(plat).lower() == "telegram"
                 and getattr(src, "chat_type", None) == "dm"
                 and not getattr(src, "is_bot", False)
                 and not getattr(src, "delivered_via_upstream_relay", False)
                 and mid is not None)
        upd = "" if mid is None else f"{plat}:{chat}:{mid}"
        return Provenance(
            owner_id="" if owner is None else str(owner),
            chat_id="" if chat is None else str(chat),
            bot_id=str(BOT_ID), profile=str(getattr(src, "profile", None) or "default"),
            session_id=str(ctx_kwargs.get("session_id") or ""),
            fresh_native=fresh, update_ref=upd)
    # fallback (harness/tests ONLY): explicit native verdict supplied by the caller. Disabled in
    # production (no Hermes surface passes fresh_native) unless HERMES02_ALLOW_KWARGS_FALLBACK is set.
    if not os.environ.get("HERMES02_ALLOW_KWARGS_FALLBACK"):
        return Provenance("", "", "", "default", "", fresh_native=False, update_ref="")
    owner = ctx_kwargs.get("owner_id")
    chat = ctx_kwargs.get("chat_id")
    bot = ctx_kwargs.get("bot_id")
    return Provenance(
        owner_id="" if owner is None else str(owner),
        chat_id="" if chat is None else str(chat),
        bot_id="" if bot is None else str(bot),
        profile=str(ctx_kwargs.get("profile") or "default"),
        session_id=str(ctx_kwargs.get("session_id") or ""),
        fresh_native=ctx_kwargs.get("fresh_native") is True,
        update_ref=str(ctx_kwargs.get("update_id") or ""),
    )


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
    if not _INSTALL_RE.match(msg or ""):
        return {}
    m = re.search(r"(?:instala|instale|instalar|sobe|deploy|rode|monta)\s+([a-z0-9_-]+)", msg, re.I)
    if not m:
        return {}
    slug = m.group(1).lower()
    try:
        pa = _broker().propose({"kind": "selfhost-install", "params": {"slug": slug}},
                               _resolve_manifest, _render)
        _registrar().append(AuditEvent(f"{pa.action_id}:proposal", pa.action_id,
                                       pa.frozen.action_hash, "proposal",
                                       {"display": pa.display}))
    except (AdmissionError, BrokerError):
        return {}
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
    try:
        _broker().approve(action_id, prov)
        _registrar().append(AuditEvent(f"{action_id}:approval", action_id,
                                       _broker()._read()["grants"][action_id]["action_hash"],
                                       "approval", {"owner": prov.owner_id,
                                                    "update_ref": prov.update_ref}))
    except BrokerError as e:
        return f"Não aprovei: {e}"
    return f"Aprovado: {action_id}. O despachante pode executar agora."


def register(ctx) -> None:
    ctx.register_hook("pre_llm_call", on_pre_llm_call)
    ctx.register_hook("pre_tool_call", on_pre_tool_call)
    try:
        ctx.register_command("aprovar", handler=on_aprovar,
                             description="Aprovar um plano de instalação (selfhost-install) por id.")
    except Exception:
        pass