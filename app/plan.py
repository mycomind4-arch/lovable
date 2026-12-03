"""Task plans, the way Manus keeps a todo list: a short numbered checklist that
lives with the conversation and is shown to the model on every turn."""

from . import db

SCHEMA = """
CREATE TABLE IF NOT EXISTS plans (
  conversation_id TEXT PRIMARY KEY,
  content TEXT NOT NULL,
  updated_at TEXT NOT NULL
)
"""

_ensured = False


def _ensure() -> None:
    global _ensured
    if not _ensured:
        db.execute(SCHEMA)
        _ensured = True


def get(conversation_id: str | None) -> str | None:
    if not conversation_id:
        return None
    _ensure()
    row = db.query_one("SELECT content FROM plans WHERE conversation_id = ?", (conversation_id,))
    return row["content"] if row else None


def set_plan(conversation_id: str, steps: list[str]) -> str:
    _ensure()
    lines = []
    for index, step in enumerate(steps, 1):
        text = str(step).strip()
        if text:
            lines.append(f"{index}. {text}")
    content = "\n".join(lines)
    db.execute(
        "INSERT INTO plans (conversation_id, content, updated_at) VALUES (?,?,?) "
        "ON CONFLICT(conversation_id) DO UPDATE SET content = excluded.content, updated_at = excluded.updated_at",
        (conversation_id, content, db.now()),
    )
    return content


def clear(conversation_id: str) -> None:
    _ensure()
    db.execute("DELETE FROM plans WHERE conversation_id = ?", (conversation_id,))
