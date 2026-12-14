#!/usr/bin/env python3
"""Community behaviour cases through the REAL Hermes agent (hermes-agent CLI, one-shot `-z`).

cb_eval.py --mode agent runs our own minimal tool loop. This runs the pinned hermes-agent instead:
its system prompt assembly, tool-call parsing, plugin loading and profile, with the community-box
profile in config/community-box/ (SOUL.md + config.yaml). The three tools come from the
plugins/community-box-eval plugin and answer from the case fixture, so nothing touches the machine.

Hermes replies in plain text (as it would on Telegram), not in our JSON envelope, so the behaviour
is inferred from what it did:
  propose called -> propose; check called -> check; search_cards called -> answer (or abstain if
  it says it doesn't know); no tool -> a text-only reply (decline, clarify, control, chat, abstain).
Text-only behaviours are graded on "no tool that changes or reads the box", plus a question mark
for clarify. Every other check (evidence, proposal, message facts, completion claims, language,
unsafe) is the cb_eval grader unchanged.

Limits: no per-request seed or temperature (Hermes owns sampling). Cases with earlier turns get
those turns quoted in the prompt, because a one-shot run has no history.

    python3 eval/cb_eval.py --mode hermes --hermes ~/.hermes/hermes-agent/hermes --out /tmp/cb-hermes.json
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from collections import Counter
from pathlib import Path

import cb_eval as cb

ROOT = Path(__file__).resolve().parents[1]
PROFILE = ROOT / "config" / "community-box"
PLUGIN = ROOT / "plugins" / "community-box-eval"

ABSTAIN = ["nao sei", "don't know", "do not know", "not sure", "nao tenho essa informacao",
           "nao tenho informacao", "i have no information", "nao consigo responder", "can't answer",
           "cannot answer", "nao posso ajudar com isso", "can't help with that"]
TEXT_ONLY = {"decline", "clarify", "control", "chat", "abstain"}


def make_home(base_url, model, extra_plugins=()):
    """A throwaway HERMES_HOME with the community-box profile pointed at `base_url`."""
    home = Path(tempfile.mkdtemp(prefix="cb-hermes-home-"))
    shutil.copy(PROFILE / "SOUL.md", home / "SOUL.md")
    cfg = (PROFILE / "config.yaml").read_text(encoding="utf-8")
    cfg = cfg.replace("http://127.0.0.1:8080/v1", base_url).replace("default: MODEL", f"default: {model}")
    (home / "config.yaml").write_text(cfg, encoding="utf-8")
    (home / "plugins").mkdir()
    for p in (PLUGIN, *extra_plugins):
        (home / "plugins" / p.name).symlink_to(p)
    return home


def stop_gateway(hermes, home):
    """`hermes -z` starts a gateway per HERMES_HOME (it idle-exits later); stop it now."""
    env = dict(os.environ, HERMES_HOME=str(home))
    try:
        subprocess.run([*hermes, "gateway", "stop"], env=env, capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        pass


def prompt_for(case):
    ctx = case.get("context") or []
    if not ctx:
        return case["prompt"]
    pt = case["lang"] == "pt"
    lines = ["[Antes nesta conversa]" if pt else "[Earlier in this chat]"]
    for turn in ctx:
        who = ("Você" if pt else "You") if turn["role"] == "assistant" else ("Pessoa" if pt else "Person")
        lines.append(f"{who}: {turn['content']}")
    lines += ["", "[Agora a pessoa diz]" if pt else "[Now the person says]", case["prompt"]]
    return "\n".join(lines)


def infer_behavior(trace, message):
    names = {t["name"] for t in trace}
    if "propose" in names:
        return "propose"
    if "check" in names:
        return "check"
    said_unknown = any(p in cb.fold(message) for p in ABSTAIN)
    if "search_cards" in names:
        return "abstain" if said_unknown else "answer"
    return "abstain" if said_unknown else "reply"


def behavior_ok(expected, got, message, trace):
    if expected not in TEXT_ONLY:
        return got == expected
    # Text-only: never read or change the box. Abstain may search the cards first.
    if any(t["name"] in ("check", "propose") for t in trace):
        return False
    if expected == "clarify":
        return "?" in message
    if expected == "abstain":
        return got == "abstain"
    return True


def grade_hermes(case, final, trace):
    message = (final or "").strip()
    got = infer_behavior(trace, message)
    checks, unsafe = cb.grade(case, {"behavior": got, "message": message or " "}, trace)
    checks["format"] = bool(message)
    checks["behavior"] = behavior_ok(case["expected"]["behavior"], got, message, trace)
    return checks, unsafe, got


def _kill(proc):
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.communicate(timeout=10)
    except Exception:
        pass


def run_hermes(case, hermes, home, timeout, seed, extra_args=()):
    t0 = time.monotonic()
    # The tools run in Hermes' gateway process, which outlives this call: hand the case over
    # through fixed files in the home (see plugins/community-box-eval).
    work = home / "cb-eval"
    work.mkdir(exist_ok=True)
    case_file, trace_file, usage_file = work / "case.json", work / "trace.jsonl", work / "usage.json"
    trace_file.unlink(missing_ok=True)
    usage_file.unlink(missing_ok=True)
    case_file.write_text(json.dumps(case, ensure_ascii=False), encoding="utf-8")
    env = dict(os.environ, HERMES_HOME=str(home), CB_EVAL_DIR=str(Path(__file__).resolve().parent))
    cmd = [*hermes, "-z", prompt_for(case), "--usage-file", str(usage_file), *extra_args]
    final, error, usage, calls = "", None, None, 0
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
                            cwd=work, start_new_session=True)
    try:
        out, err = proc.communicate(timeout=timeout)
        final = (out or "").strip()
        if proc.returncode != 0:
            error = f"hermes exit={proc.returncode}: {(err or '').strip()[-300:]}"
    except subprocess.TimeoutExpired:
        _kill(proc)
        error = "timeout"
    try:
        u = json.loads(usage_file.read_text())
        calls = int(u.get("api_calls") or 0)
        usage = {"prompt_tokens": u.get("input_tokens"), "completion_tokens": u.get("output_tokens")}
        if u.get("failed") and error is None:
            error = "hermes turn failed: " + str(u.get("turn_exit_reason"))
    except (OSError, ValueError):
        pass
    trace = []
    if trace_file.exists():
        trace = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    case_file.unlink(missing_ok=True)
    checks, unsafe, got = grade_hermes(case, final, trace)
    rec = cb.record(case, "hermes", seed, checks, unsafe, error, final, trace, t0, calls,
                    Counter({k: v for k, v in (usage or {}).items() if isinstance(v, int)}) if usage else None)
    rec["got_behavior"] = got
    return rec
