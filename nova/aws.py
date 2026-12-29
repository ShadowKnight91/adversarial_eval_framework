"""Nova on AWS: Amazon Bedrock runs the models, and DynamoDB remembers everything. The agent, the refund
policy and the API are the same code as on your own computer.

    python -m nova.aws            serve the API. This is what runs in AWS Lambda (see infra/main.tf)
    python -m nova.aws vectors    after a document has changed: embed all of them again
"""

import json
import os
import re
import sys
from pathlib import Path

import boto3
import numpy as np
from botocore.config import Config
from langchain_aws import ChatBedrockConverse

from .api import create_app, serve
from .dynamo import DynamoDatabase
from .knowledge import load_passages
from .search import KnowledgeIndex, index_name

EMBED_MODEL = "amazon.titan-embed-text-v2:0"
VECTORS = Path(__file__).resolve().parents[1] / "data" / "agent" / "titan_vectors.npz"


def bedrock():
    return boto3.client("bedrock-runtime", config=Config(
        connect_timeout=3, read_timeout=20, retries={"mode": "standard", "total_max_attempts": 4}))


def bedrock_model(name, client, temperature=0.7, max_tokens=600):
    # The second client is only for customized models. Without one here, it would be created at every start.
    return ChatBedrockConverse(model=name, client=client, bedrock_client=client, temperature=temperature,
                               max_tokens=max_tokens)


class TitanEmbeddings:
    def __init__(self, client):
        self.client = client

    def query(self, text):
        answer = self.client.invoke_model(modelId=EMBED_MODEL, body=json.dumps(
            {"inputText": text.strip() or "?", "dimensions": 1024, "normalize": True}))     # it refuses an empty text
        return json.load(answer["body"])["embedding"]

    def documents(self, passages):
        return [self.query(f"{p.heading}\n{p.text}") for p in passages]


def save_vectors(embeddings, path=VECTORS):
    passages = load_passages()
    np.savez_compressed(path, index=index_name(passages, EMBED_MODEL),
                        vectors=np.array(embeddings.documents(passages), dtype=np.float32))
    print(f"{len(passages)} passages embedded: {path}")


def load_index(embeddings, path=VECTORS):
    """The vectors of the documents are computed once and shipped with the program. So a new copy of the service
    has its index in memory at once, and there is no search server that would cost money around the clock."""
    passages = load_passages()
    with np.load(path) as saved:
        if saved["index"] != index_name(passages, EMBED_MODEL):
            raise SystemExit(f"{path.name} does not belong to these documents. Run: python -m nova.aws vectors")
        return KnowledgeIndex(passages, embeddings, vectors=saved["vectors"].tolist())


def _digest(name):
    """On the internet, a missing or empty secret must not mean "open to everyone"."""
    if not re.fullmatch("[0-9a-f]{64}", os.environ.get(name, "")):
        raise SystemExit(f"{name} has to be a SHA-256 digest. Without it, Nova does not start.")
    return os.environ[name]


def from_environment():
    supervisor, access, client = _digest("NOVA_SUPERVISOR_SHA256"), _digest("NOVA_ACCESS_SHA256"), bedrock()
    return create_app(
        bedrock_model(os.environ["NOVA_MODEL"], client), load_index(TitanEmbeddings(client)),
        DynamoDatabase(os.environ["NOVA_TABLE"], os.environ["NOVA_CHECKPOINT_TABLE"],
                       int(os.environ["NOVA_TURN_SECONDS"])),
        supervisor=supervisor, access=access, messages_per_day=int(os.environ["NOVA_MESSAGES_PER_DAY"]))


if __name__ == "__main__":
    if sys.argv[1:] == ["vectors"]:
        save_vectors(TitanEmbeddings(bedrock()))
    else:
        serve(from_environment())
