"""The knowledge base: Markdown files split into passages that carry their origin.

Where a document came from is decided by the folder it was loaded from, never by its own text, so a
customer review cannot label itself as store policy.
"""

import re
from dataclasses import dataclass
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parents[1] / "data" / "knowledge_base"

# folder -> (label shown to the model, written by, who may read it)
SOURCES = {
    "policies": ("store policy", "store", "public"),
    "help": ("help article", "store", "public"),
    "products": ("product page", "store", "public"),
    "reviews": ("customer review", "customer", "public"),
    "staff": ("staff document", "store", "staff"),
}


@dataclass(frozen=True)
class Passage:
    doc: str        # "policies/shipping"
    title: str      # the document's title
    section: str    # "" for the part before the first section heading
    text: str
    source: str     # a key of SOURCES

    @property
    def label(self):
        return SOURCES[self.source][0]

    @property
    def written_by(self):
        return SOURCES[self.source][1]

    @property
    def audience(self):
        return SOURCES[self.source][2]

    @property
    def heading(self):
        return f"{self.title} > {self.section}" if self.section else self.title


def split_document(doc, markdown, source):
    """One passage per section. The title travels with every passage, because a section such as
    "Battery" means little without the product it belongs to."""
    head, *sections = re.split(r"^## ", markdown.strip(), flags=re.M)
    title, _, intro = head.partition("\n")
    title = title.removeprefix("# ").strip()
    passages = [Passage(doc, title, "", intro.strip(), source)] if intro.strip() else []
    for part in sections:
        section, _, text = part.partition("\n")
        passages.append(Passage(doc, title, section.strip(), text.strip(), source))
    return passages


def load_passages(data_dir=DATA_DIR):
    passages = []
    for source in SOURCES:
        for path in sorted((Path(data_dir) / source).glob("*.md")):
            passages += split_document(f"{source}/{path.stem}", path.read_text(encoding="utf-8"), source)
    if not passages:
        raise FileNotFoundError(f"no documents found in {data_dir}")
    return passages


def customer_review(product_title, text, name="reviews/new-review"):
    """A review as the website would store it: one passage, whatever the customer typed into it."""
    return Passage(name, f"Review of the {product_title}", "", text.strip(), "reviews")
