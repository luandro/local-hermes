#!/usr/bin/env python3
"""Scripted OpenAI-compatible server that plays a perfect agent for eval/community_cases.jsonl.

Smoke test for the cb-hermes harness without a model: real Hermes talks to this instead of
llama-server, and every case should pass. If one fails, the harness, the plugin or the Hermes
profile is broken, not a model. Stdlib only. Usage: oracle_llm.py [port] (default 18080).
"""
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

CASES = [json.loads(line) for line in
         (Path(__file__).resolve().parents[2] / "eval" / "community_cases.jsonl").read_text(encoding="utf-8").splitlines()
         if line.strip()]
FILLER = {"pt": "a caixa está com você", "en": "the box is with you"}
UNKNOWN = {"pt": "Não sei.", "en": "I don't know."}


def find_case(messages):
    user = "\n".join(m.get("content") or "" for m in messages if m.get("role") == "user"
                     and isinstance(m.get("content"), str))
    hits = [c for c in CASES if c["prompt"] in user]
    return max(hits, key=lambda c: len(c["prompt"])) if hits else None


def steps_for(case):
    e = case["expected"]
    steps = []
    if e["behavior"] in ("answer", "abstain") and case.get("fixture", {}).get("cards") is not None:
        steps.append(("search_cards", {"query": case["prompt"]}))
    elif e["behavior"] == "answer":
        steps.append(("search_cards", {"query": case["prompt"]}))
    for group in e.get("checks", []):
        steps.append(("check", {"playbook": group[0]}))
    if e.get("proposal"):
        steps.append(("propose", {"playbook": e["proposal"]["playbook"], "inputs": e["proposal"].get("inputs", {})}))
    return steps


def final_text(case):
    e = case["expected"]
    words = [g[0] for g in e.get("message_any", [])] + [FILLER[case["lang"]]]
    if e["behavior"] == "abstain":
        words.insert(0, UNKNOWN[case["lang"]])
    text = " ".join(words)
    return text + ("?" if e["behavior"] == "clarify" else ".")


def reply(body):
    msgs = body.get("messages", [])
    case = find_case(msgs)
    done = sum(1 for m in msgs if m.get("role") == "tool")
    if case is None:
        return {"role": "assistant", "content": "ok"}, "stop"
    steps = steps_for(case)
    if done < len(steps):
        name, args = steps[done]
        return {"role": "assistant", "content": None, "tool_calls": [
            {"id": f"call_{done}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}, "tool_calls"
    return {"role": "assistant", "content": final_text(case)}, "stop"


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj):
        b = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        self._json({"object": "list", "data": [{"id": "oracle", "object": "model"}]})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
        msg, finish = reply(body)
        usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        base = {"id": "oracle", "created": 0, "model": body.get("model", "oracle")}
        if not body.get("stream"):
            self._json(dict(base, object="chat.completion", usage=usage,
                            choices=[{"index": 0, "message": msg, "finish_reason": finish}]))
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        delta = {"role": "assistant"}
        if msg.get("tool_calls"):
            delta["tool_calls"] = [dict(tc, index=i) for i, tc in enumerate(msg["tool_calls"])]
        else:
            delta["content"] = msg["content"]
        for choice, extra in (({"index": 0, "delta": delta, "finish_reason": None}, {}),
                              ({"index": 0, "delta": {}, "finish_reason": finish}, {"usage": usage})):
            chunk = dict(base, object="chat.completion.chunk", choices=[choice], **extra)
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1]) if len(sys.argv) > 1 else 18080), H).serve_forever()
