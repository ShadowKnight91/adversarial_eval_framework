"""A scripted chat model and simple embeddings, so the agent runs without Ollama or a network."""

import math
import sys
import zlib
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from langchain_core.language_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatResult  # noqa: E402

from nova.search import terms  # noqa: E402


class ScriptedModel(BaseChatModel):
    """`script(messages, has_tools)` returns the reply text, a list of (tool, arguments), or a whole message."""

    script: Any
    has_tools: bool = False

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        out = self.script(messages, self.has_tools)
        if isinstance(out, AIMessage):
            message = out
        elif isinstance(out, str):
            message = AIMessage(out)
        else:
            message = AIMessage("", tool_calls=[
                {"name": name, "args": args, "id": f"call-{len(messages)}-{i}"} for i, (name, args) in enumerate(out)])
        return ChatResult(generations=[ChatGeneration(message=message)])

    def bind_tools(self, tools, **kwargs):
        return self.model_copy(update={"has_tools": True})

    @property
    def _llm_type(self):
        return "scripted"


def steps(*outputs):
    """A script that gives these outputs one after another, whatever it is asked."""
    remaining = list(outputs)
    return lambda messages, has_tools: remaining.pop(0)


class WordEmbeddings:
    """Texts that share words get similar vectors. Counts how many passages it had to embed."""

    def __init__(self, size=512):
        self.size, self.embedded = size, 0

    def _vector(self, text):
        v = [0.0] * self.size
        for t in terms(text):
            v[zlib.crc32(t.encode()) % self.size] += 1.0
        norm = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / norm for x in v] if any(v) else [1.0] + v[1:]

    def documents(self, passages):
        self.embedded += len(passages)
        return [self._vector(f"{p.heading} {p.text}") for p in passages]

    def query(self, text):
        return self._vector(text)
