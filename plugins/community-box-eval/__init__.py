"""community-box-eval: the cb_eval mock tools as real Hermes tools (eval only).

eval/cb_eval.py has the tool schemas and the mock dispatcher; this plugin registers the same three
tools in Hermes so the real agent loop (prompt assembly, tool parsing, plugins, profile) is what
gets graded. `hermes -z` runs tools in a long-lived gateway process per HERMES_HOME, so the
per-case files live in the home, not in the environment: the current case is
$HERMES_HOME/cb-eval/case.json and each call is appended as one JSON line to
$HERMES_HOME/cb-eval/trace.jsonl. Without case.json the tools refuse, so enabling this outside the
eval does nothing.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

TOOLSET = "community_box"


def _cb_eval():
    d = os.environ.get("CB_EVAL_DIR") or str(Path(__file__).resolve().parents[2] / "eval")
    if d not in sys.path:
        sys.path.insert(0, d)
    import cb_eval  # noqa: E402
    return cb_eval


def _eval_dir() -> Path:
    try:
        from hermes_constants import get_hermes_home
        home = Path(get_hermes_home())
    except Exception:
        home = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
    return home / "cb-eval"


def _make_handler(name):
    def handler(args, **_kw):
        d = _eval_dir()
        case_path, trace_path = d / "case.json", d / "trace.jsonl"
        if not case_path.is_file():
            return "DENIED: community-box eval tools are only active inside eval/cb_hermes.py"
        case = json.loads(case_path.read_text(encoding="utf-8"))
        trace = []
        result = _cb_eval().dispatch(case, name, args, trace)
        with open(trace_path, "a", encoding="utf-8") as fh:
            for entry in trace:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return result
    return handler


def register(ctx) -> None:
    for tool in _cb_eval().TOOLS:
        fn = tool["function"]
        ctx.register_tool(name=fn["name"], toolset=TOOLSET, schema=fn,
                          handler=_make_handler(fn["name"]), description=fn["description"])
