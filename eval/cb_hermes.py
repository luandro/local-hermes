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


def stop_gateway(hermes, home, run=subprocess.run):
    """`hermes -z` starts a gateway per HERMES_HOME (it idle-exits later); ask it to stop.

    Best effort: `gateway stop` can return 0 while a process lingers, so isolation never relies on
    it. After a timeout the session moves to a fresh home instead (see HermesSession)."""
    env = dict(os.environ, HERMES_HOME=str(home))
    try:
        return run([*hermes, "gateway", "stop"], env=env, capture_output=True, timeout=120).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


class HermesSession:
    """Runs cases in a throwaway HERMES_HOME, and moves to a new one after a timeout.

    A timed-out turn may keep running in its gateway. Its fixture is withdrawn (late tool calls are
    refused) and every later case runs in a different home with its own gateway, so a surviving
    turn can never read a later case's fixture or write to its trace, whether or not it stops."""

    def __init__(self, hermes, base_url, model, make=None):
        self.hermes, self.make = hermes, make or (lambda: make_home(base_url, model))
        self.home, self.homes = self.make(), []
        self.homes.append(self.home)

    def run(self, case, timeout, seed):
        rec = run_hermes(case, self.hermes, self.home, timeout, seed)
        if rec["error"] == "timeout":
            stop_gateway(self.hermes, self.home)
            self.home = self.make()
            self.homes.append(self.home)
        return rec

    def close(self):
        for home in self.homes:
            stop_gateway(self.hermes, home)
            shutil.rmtree(home, ignore_errors=True)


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


def grade_hermes(case, final, trace):
    return cb.grade_text(case, final, trace)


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
        # The turn may still be running in the gateway: withdraw its fixture so late tool calls are
        # refused. HermesSession then moves later cases to a fresh home.
        case_file.unlink(missing_ok=True)
    except BaseException:  # Ctrl-C: the child is in its own session, so reap its group too
        _kill(proc)
        case_file.unlink(missing_ok=True)
        raise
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
