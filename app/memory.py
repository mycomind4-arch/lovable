"""Structured long-term memory that carries across conversations.

The old store was a flat list: the newest 40 rows went into every prompt and
search was a substring test. This keeps the same `memories` table and the same
tools, and adds what a long-lived assistant needs:

 * upsert: saving something already known updates it instead of piling up
 * a category, an importance and a pin flag, so what matters survives
 * recall by relevance: BM25 against the current message, with a small boost
   for importance, pins and recent use, so the prompt carries what applies now
 * episodic memory: a short digest of each finished conversation, so a later
   chat can recall what was done before
 * supersede: correcting a fact replaces the old one instead of contradicting it

No embedding service is needed; ranking is term-rarity (BM25), the same
approach the knowledge base uses, so it works offline.
"""

import math
import re
from collections import Counter

from . import db

KINDS = ("fact", "preference", "instruction", "decision", "episode")
TOKEN = re.compile(r"[a-z0-9_]+")
STOP = frozenset("""a an and are as at be but by for from has have i in is it its me my of on or
that the their them this to was we were what when where which who will with you your do does did not
no yes can could should would about into than then so if""".split())
DUPLICATE_SIMILARITY = 0.82
MAX_CONTENT = 1000

# Added to old databases on first use; the base table has only id/kind/content/created_at.
_COLUMNS = {
    "category": "TEXT NOT NULL DEFAULT ''",
    "importance": "INTEGER NOT NULL DEFAULT 3",
    "pinned": "INTEGER NOT NULL DEFAULT 0",
    "source": "TEXT NOT NULL DEFAULT ''",
    "conversation_id": "TEXT",
    "updated_at": "TEXT",
    "last_used_at": "TEXT",
    "uses": "INTEGER NOT NULL DEFAULT 0",
    "superseded_by": "TEXT",
}
_ensured = False


def ensure() -> None:
    """Migrate the table in place. Safe to call repeatedly and on old data."""
    global _ensured
    if _ensured:
        return
    have = {row["name"] for row in db.query("PRAGMA table_info(memories)")}
    for name, ddl in _COLUMNS.items():
        if name not in have:
            db.execute(f"ALTER TABLE memories ADD COLUMN {name} {ddl}")
    db.execute("CREATE INDEX IF NOT EXISTS idx_memories_kind ON memories(kind)")
    _ensured = True


def reset_cache() -> None:
    global _ensured
    _ensured = False


# ------------------------------------------------------------------ text

def tokens(text: str) -> list[str]:
    return [t for t in TOKEN.findall((text or "").lower()) if t not in STOP and len(t) > 1]


def similarity(a: str, b: str) -> float:
    """Overlap coefficient on token sets: 1.0 when one contains the other."""
    left, right = set(tokens(a)), set(tokens(b))
    if not left or not right:
        return 0.0
    return len(left & right) / min(len(left), len(right))


def _normalise(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


# ------------------------------------------------------------------ write

def remember(content: str, kind: str = "fact", category: str = "", importance: int = 3,
             pinned: bool = False, source: str = "", conversation_id: str | None = None,
             replaces: str | None = None) -> dict:
    """Store a memory. Returns {"memory": row, "action": created|updated|replaced}.

    A near-duplicate of an existing memory of the same kind updates that row
    (keeping the longer, more specific wording) instead of adding a second one.
    `replaces` names a memory this one corrects; the old row is removed.
    """
    ensure()
    content = _normalise(content)[:MAX_CONTENT]
    if not content:
        raise ValueError("content is empty")
    kind = kind if kind in KINDS else "fact"
    importance = max(1, min(5, int(importance or 3)))
    ts = db.now()

    if replaces:
        old = get(replaces)
        if old:
            db.execute("DELETE FROM memories WHERE id = ?", (replaces,))
            row = _insert(content, kind, category or old.get("category", ""),
                          max(importance, old.get("importance") or 3),
                          pinned or bool(old.get("pinned")), source, conversation_id, ts)
            db.audit("memory.replace", f"{replaces} -> {row['id']}")
            return {"memory": row, "action": "replaced"}

    for existing in list_all(kinds=[kind], limit=400):
        if similarity(content, existing["content"]) >= DUPLICATE_SIMILARITY:
            better = content if len(content) >= len(existing["content"]) else existing["content"]
            db.execute(
                "UPDATE memories SET content = ?, category = ?, importance = ?, pinned = ?, updated_at = ? "
                "WHERE id = ?",
                (better, category or existing.get("category", ""),
                 max(importance, existing.get("importance") or 3),
                 1 if (pinned or existing.get("pinned")) else 0, ts, existing["id"]))
            return {"memory": get(existing["id"]), "action": "updated"}

    return {"memory": _insert(content, kind, category, importance, pinned, source, conversation_id, ts),
            "action": "created"}


def _insert(content, kind, category, importance, pinned, source, conversation_id, ts) -> dict:
    mid = db.uid()
    db.execute(
        "INSERT INTO memories (id, kind, content, created_at, category, importance, pinned, source, "
        "conversation_id, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (mid, kind, content, ts, category, importance, 1 if pinned else 0, source, conversation_id, ts))
    return get(mid)  # type: ignore[return-value]


def update(mid: str, **fields) -> dict | None:
    ensure()
    allowed = {"content", "category", "importance", "pinned", "kind"}
    sets, values = [], []
    for key, value in fields.items():
        if key not in allowed or value is None:
            continue
        if key == "importance":
            value = max(1, min(5, int(value)))
        if key == "pinned":
            value = 1 if value else 0
        if key == "content":
            value = _normalise(value)[:MAX_CONTENT]
        if key == "kind" and value not in KINDS:
            continue
        sets.append(f"{key} = ?")
        values.append(value)
    if not sets or not get(mid):
        return get(mid)
    db.execute(f"UPDATE memories SET {', '.join(sets)}, updated_at = ? WHERE id = ?", (*values, db.now(), mid))
    return get(mid)


def forget(mid: str) -> bool:
    ensure()
    if not get(mid):
        return False
    db.execute("DELETE FROM memories WHERE id = ?", (mid,))
    return True


# ------------------------------------------------------------------- read

def get(mid: str) -> dict | None:
    ensure()
    return db.query_one("SELECT * FROM memories WHERE id = ?", (mid,))


def list_all(kinds: list[str] | None = None, limit: int = 200) -> list[dict]:
    ensure()
    if kinds:
        marks = ",".join("?" for _ in kinds)
        return db.query(f"SELECT * FROM memories WHERE kind IN ({marks}) "
                        "ORDER BY pinned DESC, importance DESC, COALESCE(updated_at, created_at) DESC LIMIT ?",
                        (*kinds, limit))
    return db.query("SELECT * FROM memories ORDER BY pinned DESC, importance DESC, "
                    "COALESCE(updated_at, created_at) DESC LIMIT ?", (limit,))


def _bm25(query_terms: list[str], docs: list[list[str]]) -> list[float]:
    if not docs or not query_terms:
        return [0.0] * len(docs)
    counters = [Counter(d) for d in docs]
    lengths = [len(d) for d in docs]
    avg = (sum(lengths) / len(lengths)) or 1
    df: Counter = Counter()
    for counter in counters:
        for term in counter:
            df[term] += 1
    total, k1, b = len(docs), 1.4, 0.75
    scores = []
    for counter, length in zip(counters, lengths, strict=True):
        score = 0.0
        for term in set(query_terms):
            tf = counter.get(term, 0)
            if not tf:
                continue
            idf = math.log(1 + (total - df[term] + 0.5) / (df[term] + 0.5))
            score += idf * (tf * (k1 + 1)) / (tf + k1 * (1 - b + b * length / avg))
        scores.append(score)
    return scores


def recall(query: str, limit: int = 8, kinds: list[str] | None = None,
           touch: bool = False) -> list[dict]:
    """The memories most relevant to `query`, best first.

    Relevance is BM25 over the memory text and its category. Importance, a pin
    and recent use nudge the order but never rescue a memory with no term in
    common with the query, except that pinned memories are always included.
    """
    ensure()
    rows = list_all(kinds=kinds, limit=500)
    if not rows:
        return []
    terms = tokens(query)
    docs = [tokens(r["content"] + " " + (r.get("category") or "")) for r in rows]
    base = _bm25(terms, docs)
    top = max(base) or 1.0
    ranked = []
    for row, score in zip(rows, base, strict=True):
        pinned = bool(row.get("pinned"))
        if score <= 0 and not pinned:
            continue
        weight = (score / top) + 0.08 * (row.get("importance") or 3) + (0.6 if pinned else 0.0)
        weight += min(0.15, 0.02 * (row.get("uses") or 0))
        ranked.append((weight, row))
    ranked.sort(key=lambda pair: pair[0], reverse=True)
    picked = [dict(row, score=round(weight, 3)) for weight, row in ranked[:max(1, min(limit, 30))]]
    if touch and picked:
        ts = db.now()
        for row in picked:
            db.execute("UPDATE memories SET uses = uses + 1, last_used_at = ? WHERE id = ?", (ts, row["id"]))
    return picked


def for_prompt(query: str = "", limit: int = 14) -> list[dict]:
    """What the system prompt should carry: pinned and relevant, then the most important."""
    ensure()
    chosen: dict[str, dict] = {}
    for row in recall(query, limit=limit, touch=True) if query.strip() else []:
        chosen[row["id"]] = row
    # Standing rules and pinned facts always ride along, even when the message shares no words.
    for row in list_all(limit=400):
        if len(chosen) >= limit:
            break
        if row.get("pinned") or (row["kind"] == "instruction" and (row.get("importance") or 3) >= 4):
            chosen.setdefault(row["id"], row)
    for row in list_all(limit=limit):  # fill the rest with the generally important
        if len(chosen) >= limit:
            break
        chosen.setdefault(row["id"], row)
    return list(chosen.values())


def stats() -> dict:
    ensure()
    rows = list_all(limit=5000)
    kinds = Counter(r["kind"] for r in rows)
    return {"total": len(rows), "pinned": sum(1 for r in rows if r.get("pinned")), "by_kind": dict(kinds)}


# --------------------------------------------------------------- episodes

def summarise_conversation(conversation_id: str, max_chars: int = 600) -> str:
    """A deterministic digest of a conversation: what was asked and what was done.

    Deliberately not an LLM call, so it works in mock mode, costs nothing and
    cannot fail the turn that triggered it.
    """
    rows = db.list_messages(conversation_id, 400)
    asks = [r["content"].strip().replace("\n", " ") for r in rows
            if r["role"] == "user" and (r["content"] or "").strip()]
    if not asks:
        return ""
    used = Counter(r["name"] for r in rows if r["role"] == "tool" and r.get("name"))
    final = next((r["content"].strip().replace("\n", " ") for r in reversed(rows)
                  if r["role"] == "assistant" and (r["content"] or "").strip()), "")
    parts = [f"Asked: {asks[0][:200]}"]
    if len(asks) > 1:
        parts.append(f"Then: {asks[-1][:140]}")
    if used:
        parts.append("Tools used: " + ", ".join(f"{name} x{n}" for name, n in used.most_common(5)))
    if final:
        parts.append(f"Outcome: {final[:200]}")
    return " | ".join(parts)[:max_chars]


def record_episode(conversation_id: str, min_user_turns: int = 2) -> dict | None:
    """Store (or refresh) one episode memory for a conversation worth remembering."""
    ensure()
    rows = db.list_messages(conversation_id, 400)
    if sum(1 for r in rows if r["role"] == "user") < min_user_turns:
        return None
    digest = summarise_conversation(conversation_id)
    if not digest:
        return None
    conv = db.get_conversation(conversation_id) or {}
    title = (conv.get("title") or "conversation").strip()
    content = f"[{title}] {digest}"[:MAX_CONTENT]
    existing = db.query_one("SELECT id FROM memories WHERE kind = 'episode' AND conversation_id = ?",
                            (conversation_id,))
    if existing:
        db.execute("UPDATE memories SET content = ?, updated_at = ? WHERE id = ?",
                   (content, db.now(), existing["id"]))
        return get(existing["id"])
    return remember_episode(content, conversation_id)


def remember_episode(content: str, conversation_id: str) -> dict:
    ensure()
    return _insert(content, "episode", "history", 2, False, "auto", conversation_id, db.now())


def prune_episodes(keep: int = 60) -> int:
    """Old episodes fade; durable facts, preferences and instructions never do."""
    ensure()
    rows = db.query("SELECT id FROM memories WHERE kind = 'episode' AND pinned = 0 "
                    "ORDER BY COALESCE(updated_at, created_at) DESC")
    stale = rows[keep:]
    for row in stale:
        db.execute("DELETE FROM memories WHERE id = ?", (row["id"],))
    return len(stale)
