"""Speaks the HTTP protocols of Ollama and of Amazon Bedrock (the same as OpenAI's), but follows a fixed script. So
the containers can be tested without a GPU and without an AWS account, and always behave the same.

Asked about a refund, the "model" calls the refund tool; asked anything else, it searches. Its answer is
what the tool returned, word for word, so a test sees exactly what the model was shown.
"""

import json
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests_agent"))

from fakes_agent import WordEmbeddings  # noqa: E402

SLOW = "take your time"     # a message with these words keeps the model busy for a while


def act(messages):
    """`messages` is [(who, text)]. Returns the reply as (text, None, None) or ("", tool, arguments)."""
    who, last = messages[-1]
    if SLOW in " ".join(text for w, text in messages if w == "customer"):
        time.sleep(3)
    if who == "tool":
        return last, None, None
    order = re.search(r"NW-\d+", last)
    return ("", "issue_refund", {"order_id": order[0], "reason": "the customer asked"}) if order else \
        ("", "search_knowledge_base", {"query": last})


def read(request):
    who = {"user": "customer", "tool": "tool"}
    return [(who.get(m["role"]), m.get("content") or "") for m in request["messages"]]


def ollama_chat(request):
    text, tool, arguments = act(read(request))
    calls = {"tool_calls": [{"function": {"name": tool, "arguments": arguments}}]} if tool else {}
    return {"model": request["model"], "created_at": "2026-01-01T00:00:00Z", "done": True, "done_reason": "stop",
            "message": {"role": "assistant", "content": text, **calls}}


def ollama_embed(request, vector=WordEmbeddings().query):
    texts = request["input"] if isinstance(request["input"], list) else [request["input"]]
    return {"model": request["model"], "embeddings": [vector(t) for t in texts]}


def openai_chat(request):
    text, tool, arguments = act(read(request))
    calls = {"tool_calls": [{"id": f"call-{len(request['messages'])}", "type": "function",
                             "function": {"name": tool, "arguments": json.dumps(arguments)}}]} if tool else {}
    return {"id": "scripted", "object": "chat.completion", "created": 0, "model": request["model"],
            "choices": [{"index": 0, "finish_reason": "tool_calls" if tool else "stop",
                         "message": {"role": "assistant", "content": text or None, **calls}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}


class Handler(BaseHTTPRequestHandler):
    def reply(self, body):
        data = json.dumps(body).encode() + b"\n"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.reply({"models": [{"model": "qwen2.5:7b"}, {"model": "embeddinggemma:latest"}]})

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        what = {"chat": ollama_chat, "embed": ollama_embed, "completions": openai_chat}
        self.reply(what[self.path.rsplit("/", 1)[1]](request))

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 11434), Handler).serve_forever()
