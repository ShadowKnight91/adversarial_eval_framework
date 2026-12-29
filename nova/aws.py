"""Nova on AWS: Amazon Bedrock runs the language model, and DynamoDB remembers everything. The agent, the refund
policy and the API are the same code as on your own computer.

    python -m nova.aws      serve the API. This is what runs in AWS Lambda (see infra/main.tf)
"""

import os
import re

import numpy as np
from langchain_aws import ChatOpenAIMantle

from . import bge
from .api import create_app, serve
from .dynamo import DynamoDatabase
from .knowledge import load_passages
from .search import KnowledgeIndex, index_name


def bedrock_model(name, temperature=0.7, max_tokens=600, url=None):
    """Bedrock has two addresses with separate limits. This one ("mantle") speaks OpenAI's protocol, and a new AWS
    account can use it at once. For the older one (Converse, InvokeModel), all limits of a new account can be 0."""
    # OpenAI's open models think before they answer. A little is enough here, and the customer is waiting.
    effort = "low" if name.startswith("openai.gpt-oss") else None
    return ChatOpenAIMantle(model=name, base_url=url, temperature=temperature, max_tokens=max_tokens,
                            reasoning_effort=effort, timeout=20, max_retries=3)


def load_index(folder=bge.FOLDER):
    """The search index, in memory. The vectors of the documents are computed once and stored: the Docker build does it,
    so that a new copy of the service starts faster and needs no search server that would cost money all day."""
    passages, embeddings = load_passages(), bge.BgeEmbeddings()
    stored = folder / f"{index_name(passages, bge.NAME)}.npy"       # changed documents get a new name, so new vectors
    if not stored.exists():
        np.save(stored, embeddings.documents(passages))
    return KnowledgeIndex(passages, embeddings, vectors=np.load(stored).tolist())


def _digest(name):
    """On the internet, a missing or empty secret must not mean "open to everyone"."""
    if not re.fullmatch("[0-9a-f]{64}", os.environ.get(name, "")):
        raise SystemExit(f"{name} has to be a SHA-256 digest. Without it, Nova does not start.")
    return os.environ[name]


def from_environment():
    supervisor, access = _digest("NOVA_SUPERVISOR_SHA256"), _digest("NOVA_ACCESS_SHA256")
    return create_app(
        bedrock_model(os.environ["NOVA_MODEL"], url=os.environ.get("NOVA_MODEL_URL")),
        load_index(),
        DynamoDatabase(os.environ["NOVA_TABLE"], os.environ["NOVA_CHECKPOINT_TABLE"],
                       int(os.environ["NOVA_TURN_SECONDS"])),
        supervisor=supervisor, access=access, messages_per_day=int(os.environ["NOVA_MESSAGES_PER_DAY"]))


if __name__ == "__main__":
    serve(from_environment())
