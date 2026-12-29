"""Gets everything around the API ready: downloads missing models, fills the search index and asks one
test question.

    python -m nova.prepare

Runs once at every start, before the API (see compose.yaml). What is already there stays as it is.
"""

import os

from qdrant_client import QdrantClient, models

from .agent import GUARD_SETS, MODEL, SEARCH_MODE, Session, build_graph, ollama_model, send
from .knowledge import load_passages
from .search import EMBED_MODEL, OLLAMA_URL, GemmaEmbeddings, KnowledgeIndex, index_name
from .store import Store

QDRANT_URL = "http://127.0.0.1:6333"


def services():
    """Where Ollama and Qdrant are: from the environment, or on this computer."""
    return os.environ.get("OLLAMA_URL", OLLAMA_URL), os.environ.get("QDRANT_URL", QDRANT_URL)


def open_index():
    """The search index on the Qdrant server."""
    ollama_url, qdrant_url = services()
    return KnowledgeIndex.open(QdrantClient(url=qdrant_url), index_name(load_passages()), GemmaEmbeddings(ollama_url))


def has_model(client, name):
    return any(m.model in (name, f"{name}:latest") for m in client.list().models)


def prepare_models(client, names, log=print):
    for name in names:
        if has_model(client, name):
            log(f"model {name}: already there")
        else:
            log(f"model {name}: downloading, this can take a while")
            client.pull(name)


def prepare_index(client, embeddings, passages, log=print):
    """Build the index for these passages, unless it is already complete, and remove older ones."""
    name = index_name(passages)
    if client.collection_exists(name) and client.count(name).count == len(passages):
        log(f"index {name}: already there")
    else:
        KnowledgeIndex(passages, embeddings, client, name)
        for field in ("written_by", "audience"):  # the two fields that the source filter uses
            client.create_payload_index(name, field, models.PayloadSchemaType.KEYWORD)
        log(f"index {name}: built from {len(passages)} passages")
    for c in client.get_collections().collections:
        if c.name.startswith("nova-") and c.name != name:
            client.delete_collection(c.name)
            log(f"index {c.name}: out of date, removed")
    return KnowledgeIndex.open(client, name, embeddings)


def ask_test_question(model, index, log=print):
    """Shows that all parts work together, and loads both models, so that the first customer does not
    have to wait for them."""
    question = "How much does express shipping cost?"
    index.search(question, mode=SEARCH_MODE)
    log(f"test question answered: {send(build_graph(model), Session(Store(), index, GUARD_SETS['all']), question).reply}")


def main():
    import ollama
    ollama_url, qdrant_url = services()
    prepare_models(ollama.Client(ollama_url), (MODEL, EMBED_MODEL))
    index = prepare_index(QdrantClient(url=qdrant_url), GemmaEmbeddings(ollama_url), load_passages())
    ask_test_question(ollama_model(base_url=ollama_url), index)


if __name__ == "__main__":
    main()
