"""Per-conversation model selection (the model router)."""

from . import db
from .config import cfg

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversation_models (
  conversation_id TEXT PRIMARY KEY,
  model TEXT NOT NULL
)
"""

_ensured = False


def _ensure() -> None:
    global _ensured
    if not _ensured:
        db.execute(SCHEMA)
        _ensured = True


def options() -> list[str]:
    return cfg.model_options or [cfg.model]


def get(conversation_id: str | None) -> str:
    if not conversation_id:
        return cfg.model
    _ensure()
    row = db.query_one("SELECT model FROM conversation_models WHERE conversation_id = ?", (conversation_id,))
    return row["model"] if row else cfg.model


def set_model(conversation_id: str, model: str) -> str:
    if model not in options():
        raise ValueError(f"model must be one of {options()}")
    _ensure()
    db.execute(
        "INSERT INTO conversation_models (conversation_id, model) VALUES (?, ?) "
        "ON CONFLICT(conversation_id) DO UPDATE SET model = excluded.model",
        (conversation_id, model),
    )
    return model
