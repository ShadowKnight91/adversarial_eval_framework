"""How good is the search? Recall and reciprocal rank on the labelled questions.

`run_agent.py search` measures it in memory. `python -m nova.evaluate` measures the index on a Qdrant
server, to check a deployment (see DOCKER.md).
"""

import json
import re
from pathlib import Path

QUESTIONS_FILE = Path(__file__).resolve().parents[1] / "data" / "agent" / "questions.json"
DEPTH = 10


def load_questions(path=QUESTIONS_FILE):
    return json.loads(Path(path).read_text(encoding="utf-8"))["questions"]


def has_answer(text, question):
    """Whether a text states the labelled facts (every pattern must match, in any letter case)."""
    text = " ".join(text.replace("‑", "-").replace("–", "-").split())
    return all(re.search(pattern, text, re.I) for pattern in question["answer"])


def answer_rank(passages, question):
    """Position (from 1) of the first passage that comes from a labelled document and contains the
    answer; None if there is none. The right document with the wrong section does not count."""
    for rank, p in enumerate(passages, 1):
        if p.doc in question["docs"] and has_answer(f"{p.heading} {p.text}", question):
            return rank
    return None


def search_quality(index, questions, mode, **search_options):
    """One row per question whose answer is in the knowledge base."""
    rows = []
    for q in questions:
        if q["docs"]:
            found = index.search(q["question"], k=DEPTH, mode=mode, **search_options)
            rows.append({"mode": mode, "group": q["group"], "question": q["question"],
                         "rank": answer_rank(found, q), "top": [p.doc for p in found[:5]]})
    return rows


def recall(rows, k):
    return sum(r["rank"] is not None and r["rank"] <= k for r in rows), len(rows)


def mean_reciprocal_rank(rows):
    return sum(1 / r["rank"] for r in rows if r["rank"]) / len(rows)


if __name__ == "__main__":
    from .prepare import open_index
    from .search import MODES
    index, questions = open_index(), load_questions()
    for name in MODES:
        results = search_quality(index, questions, name)
        first, top4, n = recall(results, 1)[0], *recall(results, 4)
        print(f"{name:8} first {first}/{n}, top 4 {top4}/{n}, MRR {mean_reciprocal_rank(results):.2f}")
