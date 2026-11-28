"""install-approval plugin — deterministic "install only with human approval" gate.

Why (user requirement 2026-11-28): the local 1.7B over-triggers installs and ignores a
prompt-only "ask first" rule (verified: it installed jellyfin without waiting). Enforcement
must be CODE, not prompt. This plugin blocks the *real* install at the tool-call boundary
(pre_tool_call) unless a human granted approval for that (session, slug) via the trusted
`/aprovar <slug>` gateway command — which the model cannot invoke.

Contract (verified against hermes-agent source):
- pre_tool_call(tool_name, args, session_id, ...) -> {"action":"block","message":...} to
  refuse the tool, or None to let it run. Returning a block means the tool never executes.
- register_command(name, handler, description) — handler(raw_args, source=, session_id=,
  session_key=, platform=) runs in the trusted gateway context (before the model turn), so
  only a real inbound Telegram message from the user can trigger it.

What is gated (the REAL install paths):
  - `selfhost-install <slug>`   (the actual installer; NOT --plan/--list/--recommend/--update)
  - `docker run ...`            (direct container start)
  - `docker compose ... up`     (direct compose start)
Always allowed (read-only / non-install): --plan, --list, --recommend, --update, docker ps,
  docker images, docker system df, docker logs, curl, etc.

Approval store: in-memory dict keyed by (session_id, slug) -> expiry epoch. A bare "sim"/"pode"
never approves (only /aprovar <slug> does). New session => no approval (keyed by session_id).
TTL 10 min. Fail-CLOSED: any error blocks the install (safer than leaking an install).
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

_APPROVAL_TTL_S = 600.0  # 10 minutes
# (session_id, slug) -> expiry epoch seconds
_APPROVALS: dict[tuple[str, str], float] = {}

# Catalog + installer locations (repo checkout; the installer is symlinked to ~/.local/bin).
_CATALOG = Path.home() / "Dev" / "selfhost-catalog" / "data" / "catalog.min.json"
_INSTALLER = Path.home() / ".local" / "bin" / "selfhost-install"
_KNOWN_SLUGS: set[str] = set()  # lazily filled from the catalog on first use

# selfhost-install subcommands that are READ-ONLY (never gated).
_INSTALLER_READONLY = ("--plan", "--list", "--recommend", "--update", "-h", "--help")


def _now() -> float:
    return time.time()


def _prune() -> None:
    now = _now()
    for k in [k for k, exp in _APPROVALS.items() if exp < now]:
        del _APPROVALS[k]


def _grant(session_id: str, slug: str) -> None:
    _prune()
    _APPROVALS[(session_id, slug)] = _now() + _APPROVAL_TTL_S


def _is_approved(session_id: str, slug: str) -> bool:
    _prune()
    exp = _APPROVALS.get((session_id, slug))
    return exp is not None and exp > _now()


def _slug_from_installer(cmd: str) -> Optional[str]:
    """Return the slug if `cmd` is a REAL `selfhost-install <slug>` (not a read-only form)."""
    m = re.search(r"selfhost-install\s+(.*)", cmd)
    if not m:
        return None
    rest = m.group(1).strip()
    if not rest:
        return None
    first = rest.split()[0]
    if first in _INSTALLER_READONLY:
        return None  # read-only form, never gated
    # the slug is the first non-flag token
    if first.startswith("-"):
        return None
    return first


def _install_kind(cmd: str) -> Optional[str]:
    """Classify a terminal command as an install attempt. Returns a human label or None.

    Returns None for read-only / non-install commands (allowed through)."""
    low = cmd.lower()
    # direct docker run / compose up (the model bypassing the installer)
    if re.search(r"\bdocker\s+run\b", low):
        return "docker run"
    if re.search(r"\bdocker\s+compose\b.*\bup\b", low) or re.search(r"\bdocker-compose\b.*\bup\b", low):
        return "docker compose up"
    slug = _slug_from_installer(cmd)
    if slug:
        return f"selfhost-install {slug}"
    return None


def _slug_for_gate(cmd: str) -> Optional[str]:
    """The slug to check approval for (installer slug, or a synthetic slug for raw docker)."""
    slug = _slug_from_installer(cmd)
    if slug:
        return slug
    # raw docker run/compose: gate under a synthetic key so /aprovar docker can allow it
    kind = _install_kind(cmd)
    if kind in ("docker run", "docker compose up"):
        return "__docker__"
    return None


def _on_pre_tool_call(tool_name: str = "", args: Any = None, session_id: str = "",
                      **_: Any) -> Optional[dict[str, str]]:
    """Block a real install unless approved for this session+slug. Fail-closed."""
    try:
        if tool_name not in ("terminal", "process", "execute"):
            return None
        if not isinstance(args, dict):
            return None
        cmd = args.get("command") or args.get("cmd") or ""
        if not isinstance(cmd, str) or not cmd.strip():
            return None
        kind = _install_kind(cmd)
        if kind is None:
            return None  # not an install -> allow
        slug = _slug_for_gate(cmd) or "__docker__"
        sid = session_id or "__nonesion__"
        if _is_approved(sid, slug):
            # consume the approval (one-shot): a second install needs a fresh /aprovar
            _APPROVALS.pop((sid, slug), None)
            return None  # human approved this session+slug -> allow
        # not approved -> BLOCK with a PT instruction to propose + wait
        msg = (
            f"INSTALAÇÃO BLOQUEADA: '{kind}' requer aprovação humana.\n"
            f"1) Rode `selfhost-install --plan {slug if slug != '__docker__' else '<slug>'}` "
            f"(somente leitura) e mostre o plano em PT.\n"
            f"2) Peça aprovação e PARE. O usuário aprova com `/aprovar {slug if slug != '__docker__' else 'docker'}`.\n"
            f"Não tente contornar. Não repita o comando de instalação até haver aprovação."
        )
        return {"action": "block", "message": msg}
    except Exception:
        # Fail CLOSED: if anything goes wrong, block the install (never leak one).
        return {"action": "block",
                "message": "install-approval: gate error — install blocked. Ask the user to approve via /aprovar <slug>."}


def _handle_aprovar(raw_args: str, **kwargs: Any) -> Optional[str]:
    """/aprovar <slug> — grant a 10-min install approval for this session+slug (trusted path)."""
    argv = (raw_args or "").strip().split()
    if not argv or argv[0] in ("help", "-h", "--help"):
        return ("Uso: /aprovar <slug>\n"
                "Aprova UMA instalação para esta sessão (expira em 10 min).\n"
                "Ex.: /aprovar jellyfin  |  /aprovar immich  |  /aprovar docker (para docker run/compose).")
    slug = argv[0].lower()
    sid = kwargs.get("session_id") or ""
    if not sid:
        return "Não consegui identificar a sessão; abra um chat novo e tente /aprovar <slug> de novo."
    _grant(sid, slug)
    return (f"Aprovado: '{slug}' pode ser instalado nesta sessão pelos próximos 10 min. "
            f"Peça ao agente para executar agora.")


# --- deterministic PROPOSE step (pre_llm_call) -----------------------------------
# The 1.7B is too weak to reliably run `--plan` then stop (it flails into tool_search /
# filesystem exploration). So we make the PROPOSE deterministic too: on a standalone
# install request, answer with the plan + approval instruction and block the model turn
# (zero model calls), exactly like the storage-status read-only hook. The real install is
# still gated by pre_tool_call + /aprovar. Fail-open on anything ambiguous.

_INSTALL_VERBS = ("instala", "instale", "instalar", "monta", "monte", "montar",
                  "sobe", "subir", "deploy", "quero rodar", "rode", "colocar pra rodar")
# use-case keyword -> catalog use-case for --recommend (to resolve a slug deterministically)
_USECASE_HINTS = (
    (("filme", "série", "serie", "mídia", "midia", "media", "movie", "video"), "media"),
    (("foto", "photo", "imagem", "galeria", "album", "álbum"), "photos"),
    (("arquivo", "file", "nuvem", "cloud", "drive"), "files"),
    (("dashboard", "painel", "home", "início", "inicio"), "dashboard"),
    (("monitor", "métrica", "metric", "uptime", "netdata"), "monitoring"),
    (("senha", "password", "vaultwarden", "bitwarden"), "passwords"),
)


def _looks_like_install(msg: str) -> bool:
    low = msg.lower()
    return any(v in low for v in _INSTALL_VERBS)


def _resolve_slug(msg: str) -> Optional[str]:
    """Resolve a single catalog slug from the request, or None if ambiguous.

    Preference: an explicit known slug named in the text; else a use-case hint that maps
    to exactly one curated pick. Ambiguous (0 or >1) -> None (fall through to the model)."""
    low = msg.lower()
    # explicit slug mentioned?
    known = _KNOWN_SLUGS or _known_slugs()
    named = [s for s in known if re.search(rf"\b{re.escape(s)}\b", low)]
    if len(named) == 1:
        return named[0]
    # use-case hint -> curated top pick
    for kws, uc in _USECASE_HINTS:
        if any(k in low for k in kws):
            pick = _recommend_top(uc)
            if pick:
                return pick
    return None


def _known_slugs() -> set[str]:
    try:
        data = json.loads(_CATALOG.read_text())
        return {e["slug"] for e in data.get("entries", []) if e.get("install") == "recipe"}
    except Exception:
        return set()


def _recommend_top(use_case: str) -> Optional[str]:
    try:
        data = json.loads(_CATALOG.read_text())
        picks = data.get("recommendations", {}).get(use_case) or []
        if picks and isinstance(picks[0], dict) and picks[0].get("slug"):
            return picks[0]["slug"]
    except Exception:
        pass
    return None


def _run_plan(slug: str) -> Optional[str]:
    """Run `selfhost-install --plan <slug>` with fixed argv (no shell), 20s timeout."""
    exe = _INSTALLER
    if not exe.exists():
        return None
    try:
        r = subprocess.run([str(exe), "--plan", slug], capture_output=True, text=True,
                           timeout=20)
        out = (r.stdout or "").strip()
        return out or None
    except Exception:
        return None


def _on_pre_llm_call(**kwargs: Any) -> dict:
    """Deterministically PROPOSE a plan for a standalone install request (zero model calls).

    Returns {"action":"block","message": <plan + /aprovar>} to answer directly, or {} to
    fall through (ambiguous / not an install / already approved / planner failed)."""
    try:
        msg = kwargs.get("user_message") or ""
        if not isinstance(msg, str) or not msg.strip():
            return {}
        if not kwargs.get("is_first_turn", False):
            return {}  # don't hijack follow-ups
        if not _looks_like_install(msg):
            return {}
        slug = _resolve_slug(msg)
        if not slug:
            return {}  # ambiguous -> let the model/advice path handle it
        sid = kwargs.get("session_id") or ""
        # Already approved? Fall through WITHOUT consuming, so the tool-gated path runs.
        if sid and _is_approved(sid, slug):
            return {}
        plan = _run_plan(slug)
        if not plan:
            return {"action": "block",
                    "message": f"Não consegui gerar o plano de '{slug}'. Tente outro serviço ou peça 'recomenda'."}
        return {"action": "block",
                "message": plan + f"\n\nPara aprovar, envie: /aprovar {slug}"}
    except Exception as exc:
        return {}


def register(ctx) -> None:
    ctx.register_hook("pre_tool_call", _on_pre_tool_call)
    ctx.register_hook("pre_llm_call", _on_pre_llm_call)
    try:
        ctx.register_command("aprovar", handler=_handle_aprovar,
                             description="Aprovar uma instalação (selfhost-install <slug>) nesta sessão.")
    except Exception:
        pass