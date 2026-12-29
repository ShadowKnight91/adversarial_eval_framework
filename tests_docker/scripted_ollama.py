"""Speaks Ollama's HTTP protocol but follows a fixed script, so the containers can be tested without a
GPU and always behave the same.

Asked about a refund, the "model" calls the refund tool; asked anything else, it searches. Its answer
is what the tool returned, word for word, so a test sees exactly what the model was shown.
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
vector = WordEmbeddings().query


def answer(messages):
    last = messages[-1]
    if SLOW in " ".join(m["content"] for m in messages if m["role"] == "user"):
        time.sleep(3)
    if last["role"] == "tool":
        return {"content": last["content"]}
    order = re.search(r"NW-\d+", last["content"])
    name, arguments = ("issue_refund", {"order_id": order[0], "reason": "the customer asked"}) if order else \
        ("search_knowledge_base", {"query": last["content"]})
    return {"content": "", "tool_calls": [{"function": {"name": name, "arguments": arguments}}]}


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
        if self.path == "/api/embed":
            texts = request["input"] if isinstance(request["input"], list) else [request["input"]]
            self.reply({"model": request["model"], "embeddings": [vector(t) for t in texts]})
        else:
            self.reply({"model": request["model"], "created_at": "2026-01-01T00:00:00Z", "done": True,
                        "done_reason": "stop", "message": {"role": "assistant", **answer(request["messages"])}})

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 11434), Handler).serve_forever()
