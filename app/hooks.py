"""Inbound webhooks: another system wakes the agent.

POST /api/hooks/<slug> with any JSON body starts a new conversation, sends the
hook's prompt template to the agent ({{body}} is replaced with the payload) and
returns the agent's reply in the response.
"""

import json

from . import db

SCHEMA = """
CREATE TABLE IF NOT EXISTS hooks (
  id TEXT PRIMARY KEY,
  slug TEXT NOT NULL UNIQUE,
  prompt_template TEXT NOT NULL,
  secret TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
)
"""

_ensured = False


def _ensure() -> None:
    global _ensured
    if not _ensured:
        db.execute(SCHEMA)
        _ensured = True


def create(slug: str, prompt_template: str, secret: str = "") -> dict:
    _ensure()
    existing = get(slug)
    if existing:
        db.execute("UPDATE hooks SET prompt_template = ?, secret = ? WHERE slug = ?",
                   (prompt_template, secret, slug))
        return get(slug)  # type: ignore[return-value]
    db.execute("INSERT INTO hooks (id, slug, prompt_template, secret, created_at) VALUES (?,?,?,?,?)",
               (db.uid(), slug, prompt_template, secret, db.now()))
    return get(slug)  # type: ignore[return-value]


def get(slug: str) -> dict | None:
    _ensure()
    return db.query_one("SELECT * FROM hooks WHERE slug = ?", (slug,))


def list_hooks() -> list[dict]:
    _ensure()
    return db.query("SELECT id, slug, prompt_template, created_at FROM hooks ORDER BY created_at DESC")


def delete(slug: str) -> None:
    _ensure()
    db.execute("DELETE FROM hooks WHERE slug = ?", (slug,))


def run(hook: dict, payload: dict) -> str:
    from .agent import run_agent

    prompt = hook["prompt_template"].replace("{{body}}", json.dumps(payload, default=str)[:6000])
    conversation = db.create_conversation(title=f"hook: {hook['slug']}")
    return run_agent(conversation["id"], prompt, interactive=False)
