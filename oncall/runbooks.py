# runbook search, the rag part
# every runbook in runbooks/*.md is cut into chunks, one per "## " section, and found two ways:
#   vectors in chromadb, for meaning ("checkout is slow" finds the latency runbook)
#   bm25 keywords, for exact names like KafkaConsumerLagHigh or OOMKilled
# and the two rankings are mixed with reciprocal rank fusion
import hashlib
import logging
import re
from pathlib import Path

from rank_bm25 import BM25Okapi

from oncall import settings

# constants
RRF_K = 60
CANDIDATES = 12
COLLECTION_PREFIX = "runbooks-"

logger = logging.getLogger(__name__)


def load_chunks(folder: Path) -> list[dict]:
    # a runbook is "# Title", a few lines about it, then "## Step" sections.
    # the title and the intro go with every chunk, so a chunk still makes sense on its own
    chunks = []
    for path in sorted(folder.glob("*.md")):
        text = path.read_text()
        parts = re.split(r"^## ", text, flags=re.MULTILINE)
        head = parts[0].strip()
        title_match = re.search(r"^# (.+)$", head, flags=re.MULTILINE)
        title = title_match.group(1).strip() if title_match else path.stem
        intro = re.sub(r"^# .+$", "", head, flags=re.MULTILINE).strip()
        for number, part in enumerate(parts[1:], start=1):
            heading, _, body = part.partition("\n")
            chunks.append(
                {
                    "id": f"{path.stem}#{number}",
                    "runbook": path.stem,
                    "title": title,
                    "heading": heading.strip(),
                    "text": f"# {title}\n{intro}\n\n## {heading.strip()}\n{body.strip()}",
                }
            )
    return chunks


def tokens(text: str) -> list[str]:
    # lowercase words, and CamelCase names split up too, so HighErrorRate also matches "error rate"
    words = re.findall(r"[A-Za-z0-9]+", text)
    found = []
    for word in words:
        found.append(word.lower())
        pieces = re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+", word)
        if len(pieces) > 1:
            found.extend(piece.lower() for piece in pieces)
    return found


class RunbookIndex:
    # the chunks, a bm25 index over them, and a chromadb collection with their vectors
    def __init__(
        self,
        folder: Path | None = None,
        embeddings: str | None = None,
        index_dir: Path | None = None,
        embedding_function=None,
    ):
        self.chunks = load_chunks(folder or settings.RUNBOOKS_DIR)
        self.position = {chunk["id"]: i for i, chunk in enumerate(self.chunks)}
        self.bm25 = BM25Okapi([tokens(c["text"]) for c in self.chunks]) if self.chunks else None
        self.collection = None
        embeddings = embeddings or settings.EMBEDDINGS
        if self.chunks and (embeddings != "none" or embedding_function is not None):
            self.collection = self.open_collection(
                index_dir or settings.INDEX_DIR, embedding_function
            )

    def open_collection(self, index_dir: Path, embedding_function):
        import chromadb

        # the collection's name carries a hash of the runbooks, so editing one builds a new
        # index and the old one is dropped
        digest = hashlib.sha256(
            "".join(c["id"] + c["text"] for c in self.chunks).encode()
        ).hexdigest()[:12]
        name = COLLECTION_PREFIX + digest
        chroma = chromadb.PersistentClient(path=str(index_dir))
        options = {"embedding_function": embedding_function} if embedding_function else {}
        existing = {c.name if hasattr(c, "name") else c for c in chroma.list_collections()}
        for old in existing:
            if old.startswith(COLLECTION_PREFIX) and old != name:
                chroma.delete_collection(old)
        collection = chroma.get_or_create_collection(name, **options)
        if collection.count() != len(self.chunks):
            logger.info("indexing %d runbook chunks into chromadb", len(self.chunks))
            collection.upsert(
                ids=[c["id"] for c in self.chunks],
                documents=[c["text"] for c in self.chunks],
                metadatas=[{"runbook": c["runbook"], "heading": c["heading"]} for c in self.chunks],
            )
        return collection

    def keyword_ranking(self, query: str) -> list[int]:
        scores = self.bm25.get_scores(tokens(query))
        ranked = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)
        return [i for i in ranked if scores[i] > 0][:CANDIDATES]

    def vector_ranking(self, query: str) -> list[int]:
        found = self.collection.query(
            query_texts=[query], n_results=min(CANDIDATES, len(self.chunks))
        )
        return [self.position[chunk_id] for chunk_id in found["ids"][0]]

    def by_id(self, ids: list[str]) -> list[dict]:
        # chunks by their ids, the ones that still exist
        return [self.chunks[self.position[i]] for i in ids if i in self.position]

    def search(self, query: str, hits: int | None = None) -> list[dict]:
        if not self.chunks:
            return []
        rankings = [self.keyword_ranking(query)]
        if self.collection is not None:
            rankings.append(self.vector_ranking(query))
        # reciprocal rank fusion: a chunk near the top of either list wins
        fused: dict[int, float] = {}
        for ranking in rankings:
            for rank, index in enumerate(ranking):
                fused[index] = fused.get(index, 0.0) + 1 / (RRF_K + rank + 1)
        best = sorted(fused, key=lambda i: fused[i], reverse=True)[: hits or settings.RUNBOOK_HITS]
        return [{**self.chunks[i], "score": round(fused[i], 4)} for i in best]


def as_text(found: list[dict]) -> str:
    # how the hits look to the llm
    if not found:
        return "no runbook matches that"
    parts = [f"[{hit['id']}]\n{hit['text']}" for hit in found]
    return "\n\n---\n\n".join(parts)
