"""A local knowledge base with BM25 retrieval.

Documents are chunked and indexed in SQLite. No embedding service is required,
so this works offline and on a machine with no API key, while still ranking by
term rarity rather than plain substring matching.
"""

import math
import re
from collections import Counter

from . import db
from .config import cfg

TOKEN = re.compile(r"[a-z0-9_]+")
CHUNK_CHARS = 1200
OVERLAP = 150


def _tokens(text: str) -> list[str]:
    return TOKEN.findall((text or "").lower())


def chunk(text: str, size: int = CHUNK_CHARS, overlap: int = OVERLAP) -> list[str]:
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= size:
        return [text]
    out = []
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            boundary = max(text.rfind("\n\n", start, end), text.rfind(". ", start, end))
            if boundary > start + size // 2:
                end = boundary + 1
        out.append(text[start:end].strip())
        if end >= len(text):
            break
        start = max(end - overlap, start + 1)
    return [piece for piece in out if piece]


def add(title: str, text: str, source: str = "manual") -> dict:
    if len(text or "") > cfg.kb_max_chars:
        return {"error": f"document is larger than {cfg.kb_max_chars} chars"}
    pieces = chunk(text)
    if not pieces:
        return {"error": "document is empty"}
    doc_id = db.kb_add_doc(title or source or "untitled", source, len(text or ""))
    for index, piece in enumerate(pieces):
        db.kb_add_chunk(doc_id, index, piece)
    db.audit("kb.add", f"{title} ({len(pieces)} chunks)")
    return {"id": doc_id, "title": title, "chunks": len(pieces), "chars": len(text or "")}


def add_file(path, title: str | None = None) -> dict:
    from pathlib import Path
    file = Path(path)
    if not file.is_file():
        return {"error": f"no such file: {path}"}
    try:
        text = file.read_text(errors="ignore")
    except OSError as exc:
        return {"error": str(exc)}
    return add(title or file.name, text, source=str(file))


def documents() -> list[dict]:
    return db.kb_docs()


def remove(doc_id: str) -> None:
    db.kb_delete(doc_id)
    db.audit("kb.delete", doc_id)


def search(query: str, limit: int = 5) -> list[dict]:
    terms = _tokens(query)
    if not terms:
        return []
    chunks = db.kb_chunks()
    if not chunks:
        return []

    docs = [Counter(_tokens(chunk["text"])) for chunk in chunks]
    lengths = [sum(counter.values()) for counter in docs]
    avg = sum(lengths) / max(len(lengths), 1)
    df = Counter()
    for counter in docs:
        for term in set(counter):
            df[term] += 1
    total = len(docs)
    k1, b = 1.5, 0.75

    scored = []
    for index, counter in enumerate(docs):
        score = 0.0
        for term in terms:
            if term not in counter:
                continue
            idf = math.log(1 + (total - df[term] + 0.5) / (df[term] + 0.5))
            tf = counter[term]
            denom = tf + k1 * (1 - b + b * lengths[index] / (avg or 1))
            score += idf * (tf * (k1 + 1)) / (denom or 1)
        if score > 0:
            scored.append((score, chunks[index]))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [
        {"score": round(score, 4), "title": chunk["title"], "source": chunk["source"],
         "doc_id": chunk["doc_id"], "chunk": chunk["ord"], "text": chunk["text"][:1200]}
        for score, chunk in scored[:max(1, min(int(limit or 5), 20))]
    ]


def stats() -> dict:
    docs = db.kb_docs()
    chunks = db.kb_chunks()
    return {"documents": len(docs), "chunks": len(chunks),
            "chars": sum(doc["chars"] for doc in docs)}
