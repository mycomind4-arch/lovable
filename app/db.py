"""SQLite persistence: conversations, messages, memory, entities, workflows."""

import json
import sqlite3
import threading
import time
import uuid

from .config import cfg

_lock = threading.RLock()
_conn: sqlite3.Connection | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL DEFAULT 'New conversation',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
  id TEXT PRIMARY KEY,
  conversation_id TEXT NOT NULL,
  role TEXT NOT NULL,
  content TEXT,
  tool_calls TEXT,
  tool_call_id TEXT,
  name TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conversation_id, created_at);
CREATE TABLE IF NOT EXISTS memories (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL DEFAULT 'fact',
  content TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS entities (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  data TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_entities_kind ON entities(kind);
CREATE TABLE IF NOT EXISTS workflows (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  cron TEXT NOT NULL,
  prompt TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1,
  last_run_at TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
  id TEXT PRIMARY KEY,
  workflow_id TEXT,
  conversation_id TEXT,
  status TEXT NOT NULL,
  output TEXT,
  started_at TEXT NOT NULL,
  finished_at TEXT
);
"""


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def uid() -> str:
    return uuid.uuid4().hex[:24]


def conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(str(cfg.db_path), check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
    return _conn


def init_db() -> None:
    with _lock:
        c = conn()
        c.executescript(SCHEMA)
        c.commit()


def execute(sql: str, params: tuple = ()) -> sqlite3.Cursor:
    with _lock:
        c = conn()
        cur = c.execute(sql, params)
        c.commit()
        return cur


def query(sql: str, params: tuple = ()) -> list[dict]:
    with _lock:
        return [dict(row) for row in conn().execute(sql, params).fetchall()]


def query_one(sql: str, params: tuple = ()) -> dict | None:
    rows = query(sql, params)
    return rows[0] if rows else None


# ---------------------------------------------------------------- conversations

def create_conversation(title: str = "New conversation") -> dict:
    cid = uid()
    ts = now()
    execute(
        "INSERT INTO conversations (id, title, created_at, updated_at) VALUES (?,?,?,?)",
        (cid, title.strip()[:120] or "New conversation", ts, ts),
    )
    return {"id": cid, "title": title, "created_at": ts, "updated_at": ts}


def list_conversations() -> list[dict]:
    return query(
        """SELECT c.*, (SELECT COUNT(*) FROM messages m WHERE m.conversation_id = c.id) AS message_count
           FROM conversations c ORDER BY c.updated_at DESC"""
    )


def get_conversation(cid: str) -> dict | None:
    return query_one("SELECT * FROM conversations WHERE id = ?", (cid,))


def touch_conversation(cid: str) -> None:
    execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (now(), cid))


def rename_conversation(cid: str, title: str) -> None:
    execute("UPDATE conversations SET title = ? WHERE id = ?", (title.strip()[:120], cid))


def delete_conversation(cid: str) -> None:
    execute("DELETE FROM messages WHERE conversation_id = ?", (cid,))
    execute("DELETE FROM conversations WHERE id = ?", (cid,))


# -------------------------------------------------------------------- messages

def add_message(conversation_id: str, role: str, content: str = "",
                tool_calls: list | None = None, tool_call_id: str | None = None,
                name: str | None = None) -> dict:
    mid = uid()
    execute(
        """INSERT INTO messages (id, conversation_id, role, content, tool_calls, tool_call_id, name, created_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (mid, conversation_id, role, content, json.dumps(tool_calls) if tool_calls else None,
         tool_call_id, name, now()),
    )
    touch_conversation(conversation_id)
    return {"id": mid, "role": role, "content": content,
            "tool_calls": tool_calls, "tool_call_id": tool_call_id, "name": name}


def list_messages(conversation_id: str, limit: int = 500) -> list[dict]:
    rows = query(
        "SELECT * FROM messages WHERE conversation_id = ? ORDER BY created_at ASC, rowid ASC LIMIT ?",
        (conversation_id, limit),
    )
    for row in rows:
        row["tool_calls"] = json.loads(row["tool_calls"]) if row["tool_calls"] else None
    return rows


def maybe_set_title(conversation_id: str, first_user_text: str) -> None:
    conv = get_conversation(conversation_id)
    if not conv or conv["title"] != "New conversation":
        return
    title = " ".join(first_user_text.split())[:70]
    if title:
        rename_conversation(conversation_id, title)


# ---------------------------------------------------------------------- memory

def save_memory(content: str, kind: str = "fact") -> dict:
    mid = uid()
    execute("INSERT INTO memories (id, kind, content, created_at) VALUES (?,?,?,?)",
            (mid, kind, content.strip(), now()))
    return {"id": mid, "kind": kind, "content": content.strip(), "created_at": now()}


def list_memories(limit: int = 200) -> list[dict]:
    return query("SELECT * FROM memories ORDER BY created_at DESC LIMIT ?", (limit,))


def delete_memory(mid: str) -> None:
    execute("DELETE FROM memories WHERE id = ?", (mid,))


# -------------------------------------------------------------------- entities

def entity_create(kind: str, data: dict) -> dict:
    eid = uid()
    ts = now()
    execute("INSERT INTO entities (id, kind, data, created_at, updated_at) VALUES (?,?,?,?,?)",
            (eid, kind, json.dumps(data), ts, ts))
    return {"id": eid, "kind": kind, **data}


def entity_list(kind: str, limit: int = 50) -> list[dict]:
    rows = query("SELECT * FROM entities WHERE kind = ? ORDER BY created_at DESC LIMIT ?", (kind, limit))
    return [{"id": r["id"], **json.loads(r["data"])} for r in rows]


def entity_get(eid: str) -> dict | None:
    row = query_one("SELECT * FROM entities WHERE id = ?", (eid,))
    return {"id": row["id"], "kind": row["kind"], **json.loads(row["data"])} if row else None


def entity_update(eid: str, data: dict) -> dict | None:
    row = query_one("SELECT * FROM entities WHERE id = ?", (eid,))
    if not row:
        return None
    merged = {**json.loads(row["data"]), **data}
    execute("UPDATE entities SET data = ?, updated_at = ? WHERE id = ?", (json.dumps(merged), now(), eid))
    return {"id": eid, "kind": row["kind"], **merged}


def entity_delete(eid: str) -> None:
    execute("DELETE FROM entities WHERE id = ?", (eid,))


# ------------------------------------------------------------------- workflows

def create_workflow(name: str, cron: str, prompt: str) -> dict:
    wid = uid()
    execute("INSERT INTO workflows (id, name, cron, prompt, enabled, created_at) VALUES (?,?,?,?,1,?)",
            (wid, name, cron, prompt, now()))
    return query_one("SELECT * FROM workflows WHERE id = ?", (wid,))  # type: ignore[return-value]


def list_workflows() -> list[dict]:
    return query("SELECT * FROM workflows ORDER BY created_at DESC")


def set_workflow_enabled(wid: str, enabled: bool) -> None:
    execute("UPDATE workflows SET enabled = ? WHERE id = ?", (1 if enabled else 0, wid))


def delete_workflow(wid: str) -> None:
    execute("DELETE FROM workflows WHERE id = ?", (wid,))


def mark_workflow_run(wid: str) -> None:
    execute("UPDATE workflows SET last_run_at = ? WHERE id = ?", (now(), wid))


def start_run(workflow_id: str | None, conversation_id: str) -> str:
    rid = uid()
    execute("INSERT INTO runs (id, workflow_id, conversation_id, status, started_at) VALUES (?,?,?,?,?)",
            (rid, workflow_id, conversation_id, "running", now()))
    return rid


def finish_run(rid: str, status: str, output: str) -> None:
    execute("UPDATE runs SET status = ?, output = ?, finished_at = ? WHERE id = ?",
            (status, output[:8000], now(), rid))


def list_runs(limit: int = 50) -> list[dict]:
    return query("SELECT * FROM runs ORDER BY started_at DESC LIMIT ?", (limit,))
