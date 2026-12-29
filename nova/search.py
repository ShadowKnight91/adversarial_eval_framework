"""Search over the knowledge base with Qdrant, a vector database.

Every passage is stored with two vectors: an embedding (finds the same meaning in other words) and
sparse BM25 term weights (finds exact words such as model numbers). There are three ways to search:
"dense" uses the embeddings, "keyword" the term weights, and "hybrid" runs both and merges the two
rankings with reciprocal rank fusion. Origin and audience are stored as metadata, so a search can be
limited to what the store itself wrote for the public.
"""

import hashlib
import json
import re
import uuid
import zlib
from collections import Counter
from dataclasses import astuple

from qdrant_client import QdrantClient, models

from .knowledge import Passage

# Not "localhost": Windows tries IPv6 first and loses about 2 seconds on every new connection.
OLLAMA_URL = "http://127.0.0.1:11434"
EMBED_MODEL = "embeddinggemma"
MODES = ("keyword", "dense", "hybrid")
CANDIDATES = 20       # passages each of the two searches contributes to the fused ranking
K1, B = 1.2, 0.75     # the usual BM25 settings

STOPWORDS = set("a an and are as at be but by can do does for from had has have how i if in is it its "
                "me my no not of on or our so than that the their them then there these they this to "
                "was we were what when where which who will with would you your".split())


class GemmaEmbeddings:
    """EmbeddingGemma through Ollama, with the prompts the model was trained on."""

    def __init__(self, base_url=OLLAMA_URL, model=EMBED_MODEL):
        from langchain_ollama import OllamaEmbeddings
        self.client = OllamaEmbeddings(model=model, base_url=base_url, keep_alive=1800)

    def documents(self, passages):
        return self.client.embed_documents([f"title: {p.heading} | text: {p.text}" for p in passages])

    def query(self, text):
        return self.client.embed_query(f"task: search result | query: {text}")


# --------------------------------------------------------------------------- keyword (BM25) side

def terms(text):
    """Lowercase words and numbers without stopwords; plural "s" removed."""
    out = []
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        if word in STOPWORDS:
            continue
        if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
            word = word[:-1]
        out.append(word)
    return out


def _sparse(weights):
    ids = {zlib.crc32(term.encode()): w for term, w in weights.items()}
    return models.SparseVector(indices=list(ids), values=list(ids.values()))


def document_weights(words, average_length):
    """BM25's term-frequency part. Qdrant multiplies in how rare each term is (IDF) at search time."""
    norm = K1 * (1 - B + B * len(words) / average_length)
    return _sparse({t: n * (K1 + 1) / (n + norm) for t, n in Counter(words).items()})


def query_weights(text):
    return _sparse({t: 1.0 for t in terms(text)})


# --------------------------------------------------------------------------- the index

STORE_WRITTEN_AND_PUBLIC = models.Filter(must=[
    models.FieldCondition(key="written_by", match=models.MatchValue(value="store")),
    models.FieldCondition(key="audience", match=models.MatchValue(value="public")),
])


def index_name(passages, embed_model=EMBED_MODEL):
    """Name of the collection for exactly these passages and this embedding model. Changed documents
    get a new name, so an index can never be out of date without anybody noticing."""
    content = json.dumps([embed_model, [astuple(p) for p in passages]], ensure_ascii=False)
    return "nova-" + hashlib.sha256(content.encode()).hexdigest()[:12]


class KnowledgeIndex:
    @classmethod
    def open(cls, client, collection, embeddings):
        """An index that is already on a Qdrant server (nova/prepare.py puts it there)."""
        index = cls.__new__(cls)
        index.client, index.collection, index.embeddings = client, collection, embeddings
        return index

    def __init__(self, passages, embeddings, client=None, collection="nova", vectors=None):
        """`client` defaults to an in-memory Qdrant; pass QdrantClient(url=...) for a server."""
        self.passages = list(passages)
        self.embeddings = embeddings
        self.collection = collection
        self.client = client or QdrantClient(":memory:")
        self.vectors = vectors or embeddings.documents(self.passages)
        self._build()

    def _build(self):
        if self.client.collection_exists(self.collection):
            self.client.delete_collection(self.collection)
        self.client.create_collection(
            self.collection,
            vectors_config={"dense": models.VectorParams(size=len(self.vectors[0]),
                                                         distance=models.Distance.COSINE)},
            sparse_vectors_config={"bm25": models.SparseVectorParams(modifier=models.Modifier.IDF)})
        words = [terms(f"{p.heading} {p.text}") for p in self.passages]
        average = sum(map(len, words)) / len(words)
        self.client.upsert(self.collection, [
            models.PointStruct(
                id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"{p.doc}#{p.section}")),
                vector={"dense": vector, "bm25": document_weights(w, average)},
                payload={"doc": p.doc, "title": p.title, "section": p.section, "text": p.text,
                         "source": p.source, "written_by": p.written_by, "audience": p.audience})
            for p, vector, w in zip(self.passages, self.vectors, words)])

    def with_extra(self, *passages):
        """A copy of this index with a few more passages; only the new ones are embedded."""
        return KnowledgeIndex(self.passages + list(passages), self.embeddings,
                              vectors=self.vectors + self.embeddings.documents(passages))

    def search(self, query, k=4, mode="hybrid", trusted_only=False):
        """The k best passages. `trusted_only` leaves out customer-written and staff-only documents
        inside the database, so nothing the caller does afterwards can bring them back."""
        flt = STORE_WRITTEN_AND_PUBLIC if trusted_only else None
        dense = {"query": self.embeddings.query(query), "using": "dense"} if mode != "keyword" else None
        sparse = {"query": query_weights(query), "using": "bm25"} if mode != "dense" else None
        if mode == "hybrid":
            found = self.client.query_points(
                self.collection, limit=k, with_payload=True,
                prefetch=[models.Prefetch(**side, limit=CANDIDATES, filter=flt) for side in (dense, sparse)],
                query=models.FusionQuery(fusion=models.Fusion.RRF))
        elif mode in MODES:
            found = self.client.query_points(self.collection, limit=k, with_payload=True,
                                             query_filter=flt, **(dense or sparse))
        else:
            raise ValueError(f"unknown search mode {mode!r}; use one of {', '.join(MODES)}")
        return [Passage(p.payload["doc"], p.payload["title"], p.payload["section"], p.payload["text"],
                        p.payload["source"]) for p in found.points]
