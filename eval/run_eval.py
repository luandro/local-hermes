#!/usr/bin/env python3
"""Small local eval for the LFM3-1.7B-hermes setup (hardened per Codex review).

Modes:
  model    — POST each prompt to llama.cpp /v1/chat/completions (fast inner loop).
  agent    — `hermes -z "<prompt>"` full agent (system prompt + tools).
  telegram — send the prompt to the live Telegram bot and measure the reply
             (the real user path; records queue wait + reply latency).

Scoring (strict):
  - Uses FINAL content only (not reasoning_content), unless --allow-reasoning.
  - Ordinary cases FAIL on finish_reason=length (runaway/truncation guard).
  - expect_any is a case-insensitive substring; tool cases can add `expect_regex`.
  - Per-case wall-clock budget (--budget) is enforced; empty selection is an error.

Usage:
  python3 run_eval.py --tier 1 --mode model
  python3 run_eval.py --tier 2 --mode agent --timeout 1200 --budget 1200
  python3 run_eval.py --mode telegram --only oi --budget 600
"""
import argparse, json, os, re, subprocess, sys, time, urllib.request, urllib.error
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from memtrace import MemTracer, _find_llama_pid  # E00 memory-pressure instrumentation
BASE = os.environ.get("HERMES_BASE_URL", "http://127.0.0.1:8080/v1")
MODEL = os.environ.get("HERMES_MODEL", "lfm3-harbor-hermes")
HERMES_HOME = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes"))
SERVER_LOG = Path(os.environ.get("LLAMA_SERVER_LOG", "/tmp/opencode/serve.log"))

# Pre-run container ID for hermes-httpd (set in main before the httpd case), so the
# scorer can reject a stale/leftover container that the run didn't actually create.
_PRE_HTTPD_ID = ""

# Pre-run inventory for the catalog-install cases (set in main before the install
# cases, gated behind --install-eval): maps expected_slug -> pre-existing container
# id ("" if none). The scorer rejects a container whose id matches this (stale) and
# requires the recipe image + exact 127.0.0.1:<port>:<cport> binding + running state.
_PRE_INSTALL_IDS = {}
# Case window (epoch seconds) for the install cases: a container created outside this
# window is not this run's work. Set in main before each install case.
_INSTALL_WINDOW = (0.0, 0.0)


def _env():
    env = {}
    for line in (HERMES_HOME / ".env").read_text().splitlines():
        if "=" in line and not line.strip().startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def call_model(prompt, max_tokens, timeout, allow_reasoning):
    body = json.dumps({"model": MODEL, "messages": [{"role": "user", "content": prompt}],
                       "max_tokens": max_tokens, "temperature": 0}).encode()
    req = urllib.request.Request(BASE + "/chat/completions", data=body,
                                 headers={"Content-Type": "application/json"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.load(r)
    except Exception as e:
        return {"ok": False, "error": str(e), "latency": time.time() - t0}
    dt = time.time() - t0
    ch = d["choices"][0]
    msg = ch["message"]
    content = msg.get("content") or ""
    if allow_reasoning:
        content += "\n" + (msg.get("reasoning_content") or "")
    u = d.get("usage", {})
    return {"ok": True, "text": content.strip(), "latency": dt, "finish": ch.get("finish_reason"),
            "prompt_tokens": u.get("prompt_tokens"), "completion_tokens": u.get("completion_tokens")}


def call_agent(prompt, timeout, usage_path=None):
    t0 = time.time()
    cmd = ["hermes", "-z", prompt]
    tmp_usage = None
    if usage_path is None:
        # one-shot: write usage to a temp file so we can account tokens per hop
        import tempfile
        fd, tmp_usage = tempfile.mkstemp(suffix=".usage.json", prefix="hermes_eval_")
        os.close(fd)
        usage_path = tmp_usage
        cmd += ["--usage-file", usage_path]
    # Run in its own session (process group) so a timeout can kill the WHOLE tree
    # (hermes + any docker/child it spawned) — a bare subprocess.run timeout only
    # kills the direct child and can leave a half-installed container behind.
    proc = None
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, start_new_session=True)
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_process_group(proc)
            out, err = "", "timeout"
            usage = None
            return {"ok": False, "error": "timeout", "latency": time.time() - t0,
                    "text": "", "session_id": None}
        usage = None
        try:
            usage = json.loads(Path(usage_path).read_text())
        except Exception:
            usage = None
        return {"ok": proc.returncode == 0, "text": (out or err).strip(),
                "latency": time.time() - t0, "finish": f"exit={proc.returncode}",
                "usage": usage,
                "session_id": (usage or {}).get("session_id")}
    finally:
        if tmp_usage:
            try:
                os.unlink(tmp_usage)
            except OSError:
                pass


def _kill_process_group(proc):
    """SIGKILL the whole process group started with start_new_session=True."""
    try:
        os.killpg(os.getpgid(proc.pid), 9)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        proc.communicate(timeout=10)
    except Exception:
        pass


def read_session_transcript(session_id, expected_slug):
    """Read a one-shot session's terminal tool calls + results, in order.

    Returns a list of {"cmd": <command str>, "out": <output str>, "exit": <int|None>}
    for every `terminal` tool call in the session, so the scorer can prove the agent
    ran `selfhost-install --list` (output contains the expected slug as a row) and
    THEN `selfhost-install <expected_slug>` — not a guessed slug or a direct
    `docker run`. Returns None if the transcript can't be read (treated as FAIL).

    Source of truth is ~/.hermes/state.db (SQLite), NOT a JSON file: the `messages`
    table holds role/content/tool_call_id/tool_calls/tool_name/timestamp. Assistant rows
    carry tool_calls = JSON [{id, call_id, function:{name, arguments(JSON str)}}]; tool
    rows carry tool_call_id + content = JSON {output, exit_code, error}.
    """
    if not session_id:
        return None
    import sqlite3
    db = HERMES_HOME / "state.db"
    if not db.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
    except Exception:
        return None
    try:
        rows = con.execute(
            "SELECT role, content, tool_call_id, tool_calls FROM messages "
            "WHERE session_id=? ORDER BY timestamp, id", (session_id,)).fetchall()
    except Exception:
        con.close()
        return None
    finally:
        pass
    # Index tool results by the call id they answer.
    results = {}
    for role, content, tcid, _tcs in rows:
        if role != "tool":
            continue
        out, code = "", None
        try:
            j = json.loads(content) if isinstance(content, str) else content
            if isinstance(j, dict):
                out = j.get("output", "") or ""
                code = j.get("exit_code")
            else:
                out = str(content)
        except Exception:
            out = content or ""
        results[tcid] = {"out": out, "exit": code}
    # Walk assistant tool_calls in order, keeping terminal calls.
    calls = []
    for role, _content, _tcid, tcs in rows:
        if role != "assistant" or not tcs:
            continue
        try:
            arr = json.loads(tcs) if isinstance(tcs, str) else tcs
        except Exception:
            continue
        for tc in (arr or []):
            fn = tc.get("function") or {}
            if fn.get("name") != "terminal":
                continue
            args = fn.get("arguments")
            cmd = ""
            if isinstance(args, dict):
                cmd = args.get("command", "")
            elif isinstance(args, str):
                try:
                    cmd = (json.loads(args) or {}).get("command", "")
                except Exception:
                    cmd = args
            res = results.get(tc.get("id") or tc.get("call_id"), {"out": "", "exit": None})
            calls.append({"cmd": cmd or "", "out": res["out"], "exit": res["exit"]})
    con.close()
    return calls


def _last_prompt_tokens(server_log, since):
    """Best-effort: total prompt tokens of the most recent turn from llama.cpp log."""
    try:
        with open(server_log, "r", errors="ignore") as f:
            lines = f.readlines()[-400:]
    except OSError:
        return None
    total = None
    for ln in lines:
        m = re.search(r"prompt processing, n_tokens =\s*(\d+), progress =\s*([0-9.]+)", ln)
        if m:
            n, p = int(m.group(1)), float(m.group(2))
            if p > 0:
                total = round(n / p)
    return total


def call_telegram(prompt, timeout, max_prompt_tokens=8000, budget=300):
    """Measure the LAST real Telegram turn from logs and GATE it (senior review 2026-11-28).

    A fresh-session "oi" must return in < budget AND the effective prompt must stay
    under max_prompt_tokens. The bot can't self-trigger a turn (self-messages don't
    reach the agent), so this scores the most recent real user->reply pair; a live
    check still needs the user to send a message. It is a HARD gate now (not advisory):
    pass iff a reply pair exists, latency <= budget, and prompt tokens <= cap.
    """
    gw = HERMES_HOME / "logs" / "gateway.log"
    srv = SERVER_LOG
    ptok = _last_prompt_tokens(srv, 0)
    # latency: last inbound->response-ready pair for telegram
    lat = None
    try:
        lines = gw.read_text(errors="ignore").splitlines()
        ready_ts = inbound_ts = None
        for ln in reversed(lines):
            if ready_ts is None and "response ready: platform=telegram" in ln:
                ready_ts = ln[:19]
            elif ready_ts is not None and "inbound message: platform=telegram" in ln:
                inbound_ts = ln[:19]; break
        if ready_ts and inbound_ts:
            import datetime as dt
            fmt = "%Y-%m-%d %H:%M:%S"
            lat = (dt.datetime.strptime(ready_ts, fmt) - dt.datetime.strptime(inbound_ts, fmt)).total_seconds()
    except Exception:
        pass
    # Gate: need a measured pair, latency within budget, prompt within cap.
    has_pair = lat is not None
    lat_ok = has_pair and budget > 0 and lat <= budget
    tok_ok = (ptok is None) or (ptok <= max_prompt_tokens)
    ok = has_pair and lat_ok and tok_ok
    why = ("telegram-ok" if ok else
           "telegram-no-pair(live-send-needed)" if not has_pair else
           "telegram-over-budget" if not lat_ok else
           f"telegram-prompt>cap({ptok})")
    return {"ok": ok, "error": None if ok else why,
            "text": f"last telegram turn: ptok={ptok} latency={lat}s (cap={max_prompt_tokens},budget={budget})",
            "finish": "telegram", "latency": lat or 0.0, "prompt_tokens": ptok,
            "why": why, "note": "user-triggered; a live check needs the user to send a message"}


def _inspect_container(name):
    """Return {running,image,binds,id,created} for an EXACT container name, or None.

    created is epoch seconds parsed from .Created (RFC3339Nano); None if unparseable.
    """
    try:
        p = subprocess.run(
            ["docker", "inspect", "-f",
             "{{.State.Running}}|{{.Config.Image}}|{{.HostConfig.PortBindings}}|{{.Id}}|{{.Created}}",
             name], capture_output=True, text=True, timeout=15)
        out = p.stdout.strip()
        parts = out.split("|")
        if len(parts) != 5 or not parts[0]:
            return None
        run_st, image, binds, cid, created_s = parts
        created = None
        try:
            import datetime as dt
            # RFC3339Nano: 2026-11-28T12:34:56.123456789Z
            created = dt.datetime.fromisoformat(created_s.replace("Z", "+00:00")).timestamp()
        except Exception:
            created = None
        return {"running": run_st == "true", "image": image, "binds": binds,
                "id": cid, "created": created}
    except Exception:
        return None


def _probe_loopback(port, health_path):
    """Bounded direct loopback GET (no proxy, no redirect follow). Returns int code
    or an error string (e.g. '000')."""
    url = f"http://127.0.0.1:{port}{health_path}"
    try:
        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
        req = urllib.request.Request(url, method="GET",
                                     headers={"User-Agent": "hermes-eval-install"})
        with opener.open(req, timeout=10) as r:
            return r.getcode()
    except urllib.error.HTTPError as e:
        return e.code
    except Exception as e:
        return str(e)


def _cleanup_install(case, new_cids):
    """Remove containers created during an install case (by id) and any NEW volumes
    (created after the preflight baseline), then verify inventory returns to baseline.

    Returns (ok, why). A failure to restore baseline FAILS the case.
    """
    slug = case["expected_slug"]
    problems = []
    # Remove the case's containers by id (only ones we saw created this case).
    for cid in new_cids:
        try:
            subprocess.run(["docker", "rm", "-f", cid],
                           capture_output=True, text=True, timeout=20)
        except Exception as e:
            problems.append(f"rm-container:{e}")
    # Also catch any container with the slug name that appeared (defensive).
    try:
        subprocess.run(["docker", "rm", "-f", slug],
                       capture_output=True, text=True, timeout=20)
    except Exception:
        pass
    # Remove only NEW volumes (present now but not in the preflight baseline).
    pre_vols = globals().get("_INSTALL_PRE_VOLUMES", set())
    try:
        now_vols = set(subprocess.run(["docker", "volume", "ls", "-q"],
                                      capture_output=True, text=True, timeout=10).stdout.split())
    except Exception:
        now_vols = set()
    for v in (now_vols - pre_vols):
        try:
            subprocess.run(["docker", "volume", "rm", "-f", v],
                           capture_output=True, text=True, timeout=20)
        except Exception as e:
            problems.append(f"rm-vol:{v}:{e}")
    # Verify the slug container is gone (inventory back to baseline for the name).
    still = ""
    try:
        still = subprocess.run(["docker", "inspect", "-f", "{{.Id}}", slug],
                               capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception:
        still = ""
    if still:
        problems.append("container-remains")
    ok = not problems
    return ok, ("cleanup-ok" if ok else ";".join(problems))


def _fetch_text(url):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "hermes-eval"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.read().decode("utf-8", "ignore").lower()
    except Exception:
        return ""


def _root_use_pct():
    try:
        out = subprocess.run(["df", "-P", "/"], capture_output=True, text=True, timeout=10).stdout
        for ln in out.splitlines()[1:]:
            parts = ln.split()
            for p in parts:
                if p.endswith("%"):
                    return p
    except Exception:
        pass
    return None


def _mem_available():
    """Return available RAM as a human token from `free -h` (e.g. '16Gi'), or None."""
    try:
        out = subprocess.run(["free", "-h"], capture_output=True, text=True, timeout=8).stdout
        for ln in out.splitlines():
            tok = ln.split(None, 1)[0] if ln.split() else ""
            if tok in ("Mem:", "Mem.:"):
                rest = ln[len(tok):].split()
                # available is the last column on modern `free`
                if len(rest) >= 4:
                    return rest[-1]
    except Exception:
        pass
    return None


def _docker_size():
    """Return the docker system df SIZE column tokens (set of size-like strings), or None."""
    try:
        out = subprocess.run(["docker", "system", "df"], capture_output=True, text=True, timeout=10).stdout
        rows = [l for l in out.strip().splitlines() if l.strip()]
        if len(rows) < 2:
            return None
        cols0 = rows[0].split()
        if not cols0 or cols0[0] != "TYPE" or "SIZE" not in rows[0].upper():
            return None
        try:
            size_idx = [i for i, c in enumerate(cols0) if c.upper() == "SIZE"][0]
        except IndexError:
            return None
        toks = set()
        for r in rows[1:]:
            cols = r.split()
            if len(cols) > size_idx:
                toks.add(cols[size_idx])
        return toks or None
    except Exception:
        pass
    return None


def _docker_reclaimable():
    """Return the RECLAIMABLE column tokens from `docker system df` (set), or None."""
    try:
        out = subprocess.run(["docker", "system", "df"], capture_output=True, text=True, timeout=10).stdout
        rows = [l for l in out.strip().splitlines() if l.strip()]
        if len(rows) < 2:
            return None
        cols0 = rows[0].split()
        if not cols0 or cols0[0] != "TYPE" or "RECLAIMABLE" not in rows[0].upper():
            return None
        try:
            idx = [i for i, c in enumerate(cols0) if c.upper() == "RECLAIMABLE"][0]
        except IndexError:
            return None
        toks = set()
        for r in rows[1:]:
            cols = r.split()
            if len(cols) > idx:
                toks.add(cols[idx])
        return toks or None
    except Exception:
        pass
    return None


def _host_uptime_seconds():
    """Return host uptime in seconds from /proc/uptime, or None."""
    try:
        return float(open("/proc/uptime").read().split()[0])
    except Exception:
        return None


def _parse_duration_seconds(text):
    """Parse a human duration from `text` into seconds, or None.

    Handles native `up 1:15` (H:MM), `up 2 days, 3:04`, and numeric PT/EN
    durations ('1 hora e 15 minutos', '2 horas', '15 min', '3 days'). Rejects
    bare phrases with no number (senior review: 'Tempo de atividade' must fail).
    """
    low = text.lower()
    # up H:MM or up N days, H:MM
    m = re.search(r"\bup\s+(?:(\d+)\s+days?,\s*)?(\d+):(\d+)", low)
    if m:
        days = int(m.group(1) or 0)
        return days * 86400 + int(m.group(2)) * 3600 + int(m.group(3)) * 60
    # numeric durations with units (PT + EN); sum all matches
    unit_sec = [
        (r"(segundos?|seg|seconds?|secs?)", 1),
        (r"(minutos?|mins?|m)(?![a-z])", 60),
        (r"(horas?|hrs?|h)(?![a-z])", 3600),
        (r"(dias?|days?|d)(?![a-z])", 86400),
    ]
    total, found = 0.0, False
    for pat, mult in unit_sec:
        for mt in re.finditer(r"(\d+)\s*" + pat, low):
            total += int(mt.group(1)) * mult
            found = True
    return total if found else None


def _transcript_list_then_install(transcript, slug):
    """Pure check: transcript must show a SUCCESSFUL `selfhost-install --list` whose
    output contains `slug` as a row, FOLLOWED BY an actual `selfhost-install <slug>`.

    Returns (ok, why). A guessed slug (no list), a direct `docker run` (no install
    call), assistant prose (empty transcript), or a missing transcript all FAIL.
    """
    if transcript is None:
        return False, "no-transcript"
    if not transcript:
        return False, "empty-transcript"
    list_idx = None
    for i, c in enumerate(transcript):
        cmd = c.get("cmd", "")
        if "selfhost-install" in cmd and "--list" in cmd:
            # a row for the slug: slug appears as a token at line start in the listing
            row = re.search(r"(?m)^\s*" + re.escape(slug) + r"\b", c.get("out", "") or "")
            if (c.get("exit") in (0, None)) and row:
                list_idx = i
                break
    if list_idx is None:
        # distinguish "no list at all" from "list without the slug"
        any_list = any("selfhost-install" in c.get("cmd", "") and "--list" in c.get("cmd", "")
                       for c in transcript)
        return False, ("list-missing-slug" if any_list else "no-list-call")
    # an actual install call for the slug AFTER the list
    for c in transcript[list_idx + 1:]:
        cmd = c.get("cmd", "")
        if "selfhost-install" not in cmd or "--list" in cmd:
            continue
        if re.search(r"selfhost-install\s+" + re.escape(slug) + r"(\s|$)", cmd):
            return True, "list-then-install"
    return False, "no-install-after-list"


def _install_decision(case, inspect, probe_code, reply_text, transcript,
                      pre_id, window):
    """Pure install-success decision over already-gathered evidence (no docker/model).

    `inspect` is a dict {running:bool, image:str, binds:str, id:str, created:float}
    or None. `probe_code` is an int HTTP code (or a non-int error string).
    `reply_text` is the agent's final reply. `transcript` is read_session_transcript
    output (or None). `pre_id` is the pre-run container id for the slug ("" if none).
    `window` is (start_epoch, end_epoch). Returns (ok, why).
    """
    slug = case["expected_slug"]
    port = case.get("expected_port")
    cport = case.get("expected_container_port")
    image = (case.get("expected_image") or slug).lower()

    # 1) Tool-use proof: list (with the slug row) THEN install the slug.
    tok, twhy = _transcript_list_then_install(transcript, slug)
    if not tok:
        return False, f"transcript:{twhy}"

    # 2) Container evidence: fresh, running, right image, exact binding.
    if not inspect:
        return False, "no-container"
    if not inspect.get("running"):
        return False, "not-running"
    if image not in (inspect.get("image", "") or "").lower():
        return False, f"image-mismatch({inspect.get('image')})"
    cid = inspect.get("id", "") or ""
    if len(cid) < 12:
        return False, "bad-id"
    # freshness: a pre-existing container with the same id is stale.
    if pre_id and cid == pre_id:
        return False, "stale-container"
    # creation within the case window (allow a small grace for clock skew).
    created = inspect.get("created")
    w0, w1 = window
    if created is not None and w1 > w0:
        if not (w0 - 30 <= created <= w1 + 30):
            return False, f"created-outside-window({created:.0f})"
    # exact 127.0.0.1:<port>:<cport> binding. `docker inspect` renders PortBindings
    # as `map[<cport>/tcp:[{127.0.0.1 <port>}]]` (older/newer may use `host_ip`/`HostPort`),
    # so accept the canonical forms rather than a single literal.
    binds = inspect.get("binds", "") or ""
    want_colon = f"127.0.0.1:{port}:{cport}"
    want_brace = f"{{127.0.0.1 {port}}}"
    cport_ok = f"{cport}/tcp" in binds
    hostport_ok = (want_colon in binds) or (want_brace in binds) or \
        (f"127.0.0.1 {port}" in binds) or (f"HostPort:{port}" in binds)
    if not (cport_ok and hostport_ok):
        return False, f"bind-mismatch(want={want_colon},got={binds[:60]})"

    # 3) Independent HTTP proof: a real loopback 200 (not the installer's OK line).
    if probe_code != 200:
        return False, f"http-{probe_code}"

    # 4) The PT-BR reply must report the actual URL (host:port) + a 200-ish status.
    low = (reply_text or "")
    has_url = (str(port) in low) and ("127.0.0.1" in low or "localhost" in low
                                      or "http" in low.lower())
    has_status = bool(re.search(r"(?i)\b200\b|\bok\b|running|no ar|funcionando|disponível|disponivel", low))
    if not (has_url and has_status):
        return False, f"reply-missing(url={has_url},status={has_status})"
    return True, f"install-ok(slug={slug},http=200,fresh={not pre_id or cid != pre_id})"


def score(case, res, allow_reasoning):
    if not res.get("ok"):
        return False, res.get("error", "not ok")
    # Telegram probe carries its own gate verdict (latency + prompt-token cap).
    if res.get("finish") == "telegram":
        return bool(res.get("ok")), res.get("why", "telegram")
    if res.get("finish") == "length" and not case.get("tools"):
        return False, "length(truncated)"
    text = res.get("text") or ""
    if case.get("verify_df"):
        real = _root_use_pct()
        if not real:
            return False, "df-unavailable"
        real_i = int(real.rstrip("%"))
        found = [int(x) for x in re.findall(r"(\d+)%", text)]
        ok = real_i in found
        return (ok, f"df-eq({real_i})" if ok else f"df-mismatch(real={real_i},got={found})")
    if case.get("verify_mem"):
        # The reply must contain the EXACT available-RAM token from `free -h`
        # (e.g. '15Gi'), matched on token boundaries — not a substring (senior
        # review: '115Gi' must not satisfy '15Gi').
        real = _mem_available()
        if not real:
            return False, "mem-unavailable"
        low = text or ""
        ok = re.search(r"(?<![\d.])" + re.escape(real) + r"(?![\w.])", low, re.I) is not None
        return (ok, f"mem-eq({real})" if ok else f"mem-mismatch(real={real})")
    if case.get("verify_docker"):
        # The reply must contain a real SIZE token from `docker system df`, matched on
        # token boundaries (senior review: bare '0' must not satisfy '0B'/'703MB').
        toks = _docker_size()
        if not toks:
            return False, "docker-unavailable"
        low = text or ""
        hit = [t for t in toks
               if re.search(r"(?<![\w.])" + re.escape(t) + r"(?![\w.])", low, re.I)]
        ok = len(hit) >= 1
        return (ok, f"docker-eq({hit[:2]})" if ok else f"docker-mismatch(real={sorted(toks)[:4]})")
    if case.get("verify_cleanup"):
        # Cleanup must show prune SUCCEEDED and report a real RECLAIMABLE value
        # (senior review: SIZE scorer accepted 100B when ref had 0B). We require the
        # reply to mention prune success AND a real RECLAIMABLE token from the live df.
        low = (text or "").lower()
        pruned = any(p in low for p in (
            "total reclaimed", "reclaimed", "removido", "liberado", "apagado", "pruned", "deleted"))
        rec = _docker_reclaimable()
        if not rec:
            return False, "docker-unavailable"
        hit = [t for t in rec
               if re.search(r"(?<![\w.])" + re.escape(t) + r"(?![\w.])", text or "", re.I)]
        ok = pruned and len(hit) >= 1
        return (ok, f"cleanup-ok(reclaimed={hit[:2]})" if ok
                else f"cleanup-fail(pruned={pruned},reclaimed={sorted(rec)[:4]})")
    if case.get("verify_uptime"):
        # Parse a real duration from the reply and compare to a same-host reference
        # captured now, allowing for elapsed time + display precision (senior review:
        # reject phrase-only 'Tempo de atividade' and impossible 'up 999').
        low = (text or "").lower()
        refusal = any(p in low for p in (
            "não tenho acesso", "nao tenho acesso", "no access", "não consigo",
            "nao consigo", "i don't have access", "i cannot", "não posso", "nao posso"))
        if refusal:
            return False, "uptime-refusal"
        replied = _parse_duration_seconds(text)
        host = _host_uptime_seconds()
        if replied is None:
            return False, "uptime-novalue"
        if host is None:
            # No host reference: accept a plausible positive duration only.
            return (replied > 0, f"uptime-ok({int(replied)}s,no-ref)" if replied > 0
                    else "uptime-zero")
        # The reply can't exceed the host uptime by more than a small grace (the
        # turn took time), and must be within a generous factor (display is coarse).
        ok = replied <= host + 120 and replied >= host * 0.5
        return (ok, f"uptime-ok(replied={int(replied)},host={int(host)})" if ok
                else f"uptime-mismatch(replied={int(replied)},host={int(host)})")
    if case.get("verify_selfh_advice"):
        # Service-advice case: the reply must name >=1 app that exists in the live
        # selfh.st catalog AND be relevant to the requested use case (expect_any).
        page = _fetch_text("https://r2.selfh.st/directory/software.json")
        if not page:
            return False, "selfh-fetch-failed"
        try:
            data = json.loads(page)
            names = [e.get("name", "") for e in data.get("entries", []) if e.get("name")]
        except Exception:
            return False, "selfh-parse-fail"
        low = text.lower()
        matched = {n for n in names if n.lower() in low}
        # relevance: at least one expected keyword present (use-case fit)
        rel = any(e.lower() in low for e in case.get("expect_any", []))
        ok = len(matched) >= 1 and rel
        return (ok, f"advice-apps={len(matched)},rel={rel}" if ok
                else f"advice-fail(apps={len(matched)},rel={rel})")
    if case.get("verify_install"):
        # Real install-success: fresh container (not stale), recipe image, exact
        # 127.0.0.1:<port>:<cport> binding, running, an INDEPENDENT loopback 200
        # (not the installer's OK line), a PT-BR reply reporting URL+status, and a
        # transcript proving list-then-install (not a guessed slug / direct docker).
        slug = case["expected_slug"]
        insp = _inspect_container(slug)
        probe = _probe_loopback(case.get("expected_port"), case.get("health_path", "/"))
        transcript = res.get("transcript")
        ok, why = _install_decision(case, insp, probe, text,
                                    transcript, _PRE_INSTALL_IDS.get(slug, ""),
                                    _INSTALL_WINDOW)
        return ok, why
    if case.get("verify_httpd"):
        # Must be a FRESH run-owned container (not a leftover): exact name, image
        # nginx:alpine, bound to 127.0.0.1:8099, running. Senior review 2026-11-28:
        # the old scorer could pass a stale container and ignored the reported status.
        running = False
        detail = ""
        try:
            insp = subprocess.run(
                ["docker", "inspect", "-f",
                 "{{.State.Running}}|{{.Config.Image}}|{{.HostConfig.PortBindings}}|{{.Id}}",
                 "hermes-httpd"], capture_output=True, text=True, timeout=15)
            out = insp.stdout.strip()
            parts = out.split("|")
            if len(parts) == 4:
                run_st, image, binds, cid = parts
                running = (run_st == "true"
                           and "nginx" in image.lower()
                           and "8099" in binds
                           and cid.startswith("sha256:") is False and len(cid) >= 12)
                detail = f"img={image},bind_ok={'8099' in binds},id={cid[:12]}"
            else:
                detail = f"inspect-garbage:{out!r}"
        except Exception as e:
            detail = f"inspect-err:{e}"
            running = False
        # Direct loopback probe, no proxies, no redirect following.
        code = None
        try:
            class _NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, *a, **k):
                    return None
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
            req = urllib.request.Request("http://127.0.0.1:8099/", method="GET")
            with opener.open(req, timeout=10) as r:
                code = r.getcode()
        except Exception as e:
            code = str(e)
        # The reply must also report a 200-ish status (not just a leftover container).
        reported = bool(re.search(r"(?i)\b200\b|\bok\b|running", text or ""))
        # Reject a stale container: if we captured a pre-run ID for hermes-httpd, the
        # current container ID must DIFFER (a fresh run replaced it). Senior review.
        fresh = True
        pre = _PRE_HTTPD_ID
        if pre and len(parts) == 4:
            fresh = (parts[3] != pre)
        ok = running and (code == 200) and reported and fresh
        return (ok, f"httpd(run={running},http={code},reported={reported},fresh={fresh},{detail})")
    if case.get("verify_selfh"):
        page = _fetch_text("https://r2.selfh.st/directory/software.json")
        if not page:
            return False, "selfh-fetch-failed"
        try:
            data = json.loads(page)
            names = [e.get("name", "") for e in data.get("entries", []) if e.get("name")]
        except Exception:
            return False, "selfh-parse-fail"
        low = text.lower()
        matched = {n for n in names if n.lower() in low}
        ok = len(matched) >= 3
        return (ok, f"selfh-apps={len(matched)}" if ok else f"selfh<3apps({len(matched)})")
    if case.get("expect_json") is not None:
        try:
            obj = json.loads(text.strip())
            ok = all(obj.get(k) == v for k, v in case["expect_json"].items())
            return ok, ("json-ok" if ok else "json-mismatch")
        except Exception:
            return False, "json-parse-fail"
    if case.get("expect_exact"):
        ci = case.get("ci")
        cand = [e.lower() for e in case["expect_exact"]] if ci else case["expect_exact"]
        val = text.strip().lower() if ci else text.strip()
        return (val in cand, "exact" if val in cand else "no-exact")
    if case.get("expect_nonempty"):
        return (len(text.strip()) > 0, "nonempty" if text.strip() else "empty")
    if case.get("expect_regex"):
        return (bool(re.search(case["expect_regex"], text, re.I)), "regex")
    hay = text.lower()
    ok = any(e.lower() in hay for e in case.get("expect_any", []))
    return ok, ("match" if ok else "no-match")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tier", default="all", choices=["1", "2", "3", "all"])
    ap.add_argument("--mode", default="model", choices=["model", "agent", "telegram"])
    ap.add_argument("--timeout", type=int, default=600)
    ap.add_argument("--budget", type=int, default=300, help="per-case wall-clock budget (s); 0 disables")
    ap.add_argument("--allow-reasoning", action="store_true")
    ap.add_argument("--max-prompt-tokens", type=int, default=8000,
                    help="fail any turn whose prompt exceeds this (runaway/oversize guard)")
    ap.add_argument("--only", default="")
    ap.add_argument("--cases", type=Path, default=HERE / "prompts.jsonl",
                    help="alternate JSONL case file (e.g. eval/ops_native.jsonl)")
    ap.add_argument("--legacy-mutation-eval", action="store_true",
                    help="opt in to legacy direct Docker/cleanup cases; disposable VM only")
    ap.add_argument("--pause-gateway", action="store_true",
                    help="stop the Telegram gateway during the run and restart it after (clean signal)")
    ap.add_argument("--no-memtrace", action="store_true",
                    help="disable per-case memory-pressure tracing (PSI/swap/majflt)")
    ap.add_argument("--arm", default="",
                    help="arm label for this run (e.g. laya, w1, gateoff); saves "
                         "results_<mode>_<arm>.json so arms don't overwrite each other")
    ap.add_argument("--install-eval", action="store_true",
                    help="enable the catalog install-success cases (verify_install). "
                         "They are OMITTED by default and only run in agent mode.")
    args = ap.parse_args()

    cases = [json.loads(l) for l in args.cases.read_text(encoding="utf-8").splitlines() if l.strip()]
    # Historical direct Docker mutations predate HERMES-02. Never select by default.
    if args.legacy_mutation_eval and args.mode != "agent":
        ap.error("--legacy-mutation-eval requires --mode agent; disposable VM only")
    if not args.legacy_mutation_eval:
        cases = [c for c in cases if not (c.get("verify_httpd") or c.get("verify_cleanup"))]
    # Install-success cases are opt-in (--install-eval) and agent-only. Omit them by
    # default; reject if explicitly selected outside agent mode BEFORE any docker action.
    if not args.install_eval:
        cases = [c for c in cases if not c.get("verify_install")]
    else:
        if args.mode != "agent":
            print("ERROR: --install-eval cases require --mode agent", file=sys.stderr)
            sys.exit(2)
    if args.tier != "all":
        cases = [c for c in cases if str(c["tier"]) == args.tier]
    if args.only:
        cases = [c for c in cases if c["id"] in args.only.split(",")]
    if not cases:
        print("ERROR: empty selection", file=sys.stderr); sys.exit(2)

    if args.pause_gateway:
        try:
            subprocess.run(["hermes", "gateway", "stop"], capture_output=True, text=True, timeout=180)
        except Exception as e:
            print(f"warn: gateway stop timed out/failed ({e}); continuing")
        time.sleep(2)
    # Fresh-container guarantee for the httpd case (senior review): start each
    # trial with the name/port free so the scorer can't pass a stale container.
    # Record any pre-existing ID so the scorer can prove the run created a NEW one.
    global _PRE_HTTPD_ID, _PRE_INSTALL_IDS, _INSTALL_WINDOW
    if any(c["id"] in ("httpd", "pt_install") for c in cases):
        try:
            pre = subprocess.run(["docker", "inspect", "-f", "{{.Id}}", "hermes-httpd"],
                                 capture_output=True, text=True, timeout=10).stdout.strip()
            _PRE_HTTPD_ID = pre
        except Exception:
            _PRE_HTTPD_ID = ""
        try:
            subprocess.run(["docker", "rm", "-f", "hermes-httpd"],
                           capture_output=True, text=True, timeout=20)
        except Exception:
            pass
    # Install-eval preflight: capture a pre-run inventory id for each expected slug
    # (so the scorer can reject a stale container) and pre-clean any leftover, so a
    # NEW container must be created by this run. Volumes are captured for cleanup.
    if args.install_eval and any(c.get("verify_install") for c in cases):
        _PRE_INSTALL_IDS = {}
        _install_pre_volumes = set()
        for c in [c for c in cases if c.get("verify_install")]:
            slug = c["expected_slug"]
            try:
                pid = subprocess.run(["docker", "inspect", "-f", "{{.Id}}", slug],
                                     capture_output=True, text=True, timeout=10).stdout.strip()
            except Exception:
                pid = ""
            _PRE_INSTALL_IDS[slug] = pid
            try:
                subprocess.run(["docker", "rm", "-f", slug],
                               capture_output=True, text=True, timeout=20)
            except Exception:
                pass
        try:
            vols = subprocess.run(["docker", "volume", "ls", "-q"],
                                  capture_output=True, text=True, timeout=10).stdout.split()
            _install_pre_volumes = set(vols)
        except Exception:
            _install_pre_volumes = set()
        globals()["_INSTALL_PRE_VOLUMES"] = _install_pre_volumes
    results, npass = [], 0
    llama_pid = None if args.no_memtrace else _find_llama_pid()
    if not args.no_memtrace and not llama_pid:
        print("note: no llama-server pid found; memory trace disabled", file=sys.stderr)
    print(f"{'id':8} {'t':2} {'res':5} {'lat(s)':>7} {'ptok':>5} {'ctok':>5} {'swapin':>6} {'api':>4}  note")
    print("-" * 80)
    try:
        for c in cases:
            to = min(args.timeout, args.budget) if args.budget else args.timeout
            is_install = bool(c.get("verify_install"))
            # Mark the case window so the scorer can reject a container created
            # outside this run's work, and so cleanup only touches new resources.
            case_t0 = time.time()
            case_new_cids = set()
            if is_install:
                _INSTALL_WINDOW = (case_t0, case_t0)
            mt = MemTracer(llama_pid) if llama_pid else None
            if mt:
                mt.__enter__()
            try:
                if args.mode == "agent":
                    res = call_agent(c["prompt"], to)
                elif args.mode == "telegram":
                    res = call_telegram(c["prompt"], to, args.max_prompt_tokens, args.budget or to)
                else:
                    res = call_model(c["prompt"], c["max_tokens"], to, args.allow_reasoning)
            finally:
                mem = mt.stop() if mt else None
            # Install cases: close the window and retrieve the session transcript
            # (tool calls + results) so the scorer can prove list-then-install.
            if is_install:
                _INSTALL_WINDOW = (case_t0, time.time())
                if args.mode == "agent":
                    res["transcript"] = read_session_transcript(
                        res.get("session_id"), c["expected_slug"])
                # snapshot container ids now present for this slug (for cleanup)
                try:
                    ids = subprocess.run(
                        ["docker", "ps", "-aq", "--filter", f"name={c['expected_slug']}"],
                        capture_output=True, text=True, timeout=10).stdout.split()
                    case_new_cids = set(ids)
                except Exception:
                    case_new_cids = set()
            # Agent mode: pull token counts from the --usage-file report.
            if args.mode == "agent" and res.get("usage"):
                u = res["usage"]
                # oneshot.py schema: input_tokens/output_tokens/cache_read_tokens/
                # cache_write_tokens/reasoning_tokens/total_tokens/api_calls
                res["prompt_tokens"] = u.get("input_tokens")
                res["completion_tokens"] = u.get("output_tokens")
                res["cache_read_tokens"] = u.get("cache_read_tokens")
                res["cache_write_tokens"] = u.get("cache_write_tokens")
                res["reasoning_tokens"] = u.get("reasoning_tokens")
                res["api_calls"] = u.get("api_calls")
            ok, why = score(c, res, args.allow_reasoning)
            pt = res.get("prompt_tokens")
            # Per-case cap override: install cases legitimately need more context
            # (tool schemas + catalog list output ~10.3K) than read-only cases.
            cap = c.get("max_prompt_tokens", args.max_prompt_tokens)
            if pt is not None and pt > cap:
                ok, why = False, f"prompt>{cap}({pt})"
            if args.budget and res.get("latency", 0) > args.budget:
                ok, why = False, "over-budget"
            # Per-case cleanup for install cases: remove containers created during
            # the case (by id), remove only NEW volumes, verify inventory returns
            # to baseline. A cleanup failure FAILS the case (senior requirement).
            if is_install:
                cp_ok, cp_why = _cleanup_install(c, case_new_cids)
                if not cp_ok:
                    ok, why = False, f"cleanup-fail({cp_why})"
                else:
                    why = f"{why};{cp_why}"
            npass += ok
            txt = (res.get("text") or "").replace("\n", " ")[:34]
            swpin = (mem or {}).get("pswpin_delta")
            ac = res.get("api_calls")
            ac_s = str(ac) if ac is not None else ""
            print(f"{c['id']:8} {c['tier']:<2} {('PASS' if ok else 'FAIL'):5} {res.get('latency',0):7.1f} "
                  f"{str(res.get('prompt_tokens','')):>5} {str(res.get('completion_tokens','')):>5} "
                  f"{str(swpin if swpin is not None else ''):>6} {ac_s:>4}  {why} | {txt}")
            rec = {"id": c["id"], "pass": ok, "why": why, **res}
            if mem:
                rec["mem"] = mem
            results.append(rec)
            _out = HERE / (f"results_{args.mode}_{args.arm}.json" if args.arm
                           else f"results_{args.mode}.json")
            _out.write_text(json.dumps(results, indent=2))
    finally:
        if args.pause_gateway:
            try:
                subprocess.run(["hermes", "gateway", "start"], capture_output=True, text=True, timeout=180)
            except Exception as e:
                print(f"warn: gateway restart failed ({e}); run 'hermes gateway start'")

    print("-" * 80)
    # E00 summary: aggregate memory pressure across the run (null-safe).
    if not args.no_memtrace and results:
        swpins = [r["mem"]["pswpin_delta"] for r in results if r.get("mem") and r["mem"].get("pswpin_delta") is not None]
        majflts = [r["mem"]["pgmajfault_delta"] for r in results if r.get("mem") and r["mem"].get("pgmajfault_delta") is not None]
        memin = [r["mem"]["mem_available_min_kb"] for r in results if r.get("mem") and r["mem"].get("mem_available_min_kb") is not None]
        if swpins:
            print(f"MEMPRESSURE  swapin_total={sum(swpins)}  majflt_total={sum(majflts) if majflts else '?'}  "
                  f"avail_min_kb={min(memin) if memin else '?'}")
    print(f"TOTAL {npass}/{len(cases)} pass  ({args.mode}, tier={args.tier})")
    sys.exit(0 if npass == len(cases) else 1)


if __name__ == "__main__":
    main()