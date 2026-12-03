"""SQLite persistence: conversations, messages, memory, entities, workflows,
snapshots, knowledge base, usage, audit log, API keys and settings."""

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
CREATE TABLE IF NOT EXISTS snapshots (
  id TEXT PRIMARY KEY,
  conversation_id TEXT,
  label TEXT,
  files INTEGER NOT NULL DEFAULT 0,
  bytes INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
  id TEXT PRIMARY KEY,
  actor TEXT,
  action TEXT NOT NULL,
  detail TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_created ON audit(created_at);
CREATE TABLE IF NOT EXISTS usage (
  id TEXT PRIMARY KEY,
  conversation_id TEXT,
  model TEXT,
  provider TEXT,
  prompt_tokens INTEGER NOT NULL DEFAULT 0,
  completion_tokens INTEGER NOT NULL DEFAULT 0,
  cost REAL NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS api_keys (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'admin',
  key_hash TEXT NOT NULL,
  prefix TEXT NOT NULL,
  created_at TEXT NOT NULL,
  last_used_at TEXT,
  revoked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS settings (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_docs (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  source TEXT,
  chars INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_chunks (
  id TEXT PRIMARY KEY,
  doc_id TEXT NOT NULL,
  ord INTEGER NOT NULL,
  text TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_kb_chunks_doc ON kb_chunks(doc_id);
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
    """Delete a conversation and every row that belongs to it."""
    for table in ("messages", "plans", "conversation_models", "approvals", "snapshots",
                  "channel_links", "usage"):
        try:
            column = "conversation_id"
            execute(f"DELETE FROM {table} WHERE {column} = ?", (cid,))
        except sqlite3.OperationalError:
            continue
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


def list_messages(conversation_id: str, limit: int | None = None, offset: int = 0) -> list[dict]:
    """Messages in order.

    With a limit, return the NEWEST `limit` messages in ascending order. The
    previous version kept the oldest ones, which silently dropped the current
    turn from the model's context once a conversation got long.
    """
    # rowid is the insertion order and is the only stable tiebreaker: several
    # messages can share a created_at second.
    if limit:
        rows = query(
            """SELECT * FROM (
                   SELECT rowid AS seq, * FROM messages WHERE conversation_id = ?
                   ORDER BY seq DESC LIMIT ?
               ) ORDER BY seq ASC""",
            (conversation_id, int(limit)),
        )
    else:
        rows = query(
            "SELECT rowid AS seq, * FROM messages WHERE conversation_id = ? ORDER BY seq ASC "
            "LIMIT -1 OFFSET ?",
            (conversation_id, int(offset or 0)),
        )
    for row in rows:
        row["tool_calls"] = json.loads(row["tool_calls"]) if row["tool_calls"] else None
    return rows


def count_messages(conversation_id: str) -> int:
    row = query_one("SELECT COUNT(*) AS n FROM messages WHERE conversation_id = ?", (conversation_id,))
    return int(row["n"]) if row else 0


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


# ------------------------------------------------------------------ snapshots

def add_snapshot(snapshot_id: str, conversation_id: str | None, label: str,
                 files: int, size: int) -> dict:
    execute("INSERT INTO snapshots (id, conversation_id, label, files, bytes, created_at) "
            "VALUES (?,?,?,?,?,?)", (snapshot_id, conversation_id, label[:160], files, size, now()))
    return query_one("SELECT * FROM snapshots WHERE id = ?", (snapshot_id,))  # type: ignore[return-value]


def list_snapshots(limit: int = 50, conversation_id: str | None = None) -> list[dict]:
    if conversation_id:
        return query("SELECT * FROM snapshots WHERE conversation_id = ? ORDER BY created_at DESC LIMIT ?",
                     (conversation_id, limit))
    return query("SELECT * FROM snapshots ORDER BY created_at DESC LIMIT ?", (limit,))


def get_snapshot(snapshot_id: str) -> dict | None:
    return query_one("SELECT * FROM snapshots WHERE id = ?", (snapshot_id,))


def delete_snapshot(snapshot_id: str) -> None:
    execute("DELETE FROM snapshots WHERE id = ?", (snapshot_id,))


def prune_snapshots(keep: int) -> None:
    rows = list_snapshots(limit=10_000)
    for row in rows[int(keep):]:
        delete_snapshot(row["id"])


# ---------------------------------------------------------------------- audit

def audit(action: str, detail: str = "", actor: str = "local") -> None:
    if not cfg.audit_enabled:
        return
    execute("INSERT INTO audit (id, actor, action, detail, created_at) VALUES (?,?,?,?,?)",
            (uid(), actor, action[:80], detail[:2000], now()))


def list_audit(limit: int = 100) -> list[dict]:
    return query("SELECT * FROM audit ORDER BY created_at DESC LIMIT ?", (limit,))


# ---------------------------------------------------------------------- usage

def add_usage(conversation_id: str | None, model: str, provider: str,
              prompt_tokens: int, completion_tokens: int, cost: float) -> None:
    execute("""INSERT INTO usage (id, conversation_id, model, provider, prompt_tokens,
               completion_tokens, cost, created_at) VALUES (?,?,?,?,?,?,?,?)""",
            (uid(), conversation_id, model, provider, int(prompt_tokens),
             int(completion_tokens), float(cost), now()))


def usage_summary() -> dict:
    row = query_one("""SELECT COUNT(*) AS calls, COALESCE(SUM(prompt_tokens),0) AS prompt_tokens,
                       COALESCE(SUM(completion_tokens),0) AS completion_tokens,
                       COALESCE(SUM(cost),0) AS cost FROM usage""") or {}
    today = query_one("""SELECT COALESCE(SUM(cost),0) AS cost, COUNT(*) AS calls FROM usage
                         WHERE created_at >= ?""", (time.strftime("%Y-%m-%dT00:00:00Z", time.gmtime()),)) or {}
    return {
        "calls": int(row.get("calls") or 0),
        "prompt_tokens": int(row.get("prompt_tokens") or 0),
        "completion_tokens": int(row.get("completion_tokens") or 0),
        "cost": round(float(row.get("cost") or 0), 6),
        "today_cost": round(float(today.get("cost") or 0), 6),
        "today_calls": int(today.get("calls") or 0),
    }


def list_usage(limit: int = 100) -> list[dict]:
    return query("SELECT * FROM usage ORDER BY created_at DESC LIMIT ?", (limit,))


# ------------------------------------------------------------------- api keys

def add_api_key(name: str, role: str, key_hash: str, prefix: str) -> dict:
    kid = uid()
    execute("INSERT INTO api_keys (id, name, role, key_hash, prefix, created_at) VALUES (?,?,?,?,?,?)",
            (kid, name, role, key_hash, prefix, now()))
    return query_one("SELECT id, name, role, prefix, created_at, revoked FROM api_keys WHERE id = ?",
                     (kid,))  # type: ignore[return-value]


def list_api_keys() -> list[dict]:
    return query("SELECT id, name, role, prefix, created_at, last_used_at, revoked "
                 "FROM api_keys ORDER BY created_at DESC")


def key_by_hash(key_hash: str) -> dict | None:
    return query_one("SELECT * FROM api_keys WHERE key_hash = ? AND revoked = 0", (key_hash,))


def touch_api_key(kid: str) -> None:
    execute("UPDATE api_keys SET last_used_at = ? WHERE id = ?", (now(), kid))


def revoke_api_key(kid: str) -> None:
    execute("UPDATE api_keys SET revoked = 1 WHERE id = ?", (kid,))


def has_api_keys() -> bool:
    row = query_one("SELECT COUNT(*) AS n FROM api_keys WHERE revoked = 0")
    return bool(row and row["n"])


# -------------------------------------------------------------------- settings

def set_setting(key: str, value) -> None:
    execute("INSERT INTO settings (key, value, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, json.dumps(value), now()))


def get_setting(key: str, default=None):
    row = query_one("SELECT value FROM settings WHERE key = ?", (key,))
    if not row:
        return default
    try:
        return json.loads(row["value"])
    except ValueError:
        return row["value"]


def all_settings() -> dict:
    out = {}
    for row in query("SELECT key, value FROM settings"):
        try:
            out[row["key"]] = json.loads(row["value"])
        except ValueError:
            out[row["key"]] = row["value"]
    return out


# ------------------------------------------------------------- knowledge base

def kb_add_doc(title: str, source: str, chars: int) -> str:
    did = uid()
    execute("INSERT INTO kb_docs (id, title, source, chars, created_at) VALUES (?,?,?,?,?)",
            (did, title[:200], source[:400], chars, now()))
    return did


def kb_add_chunk(doc_id: str, ord: int, text: str) -> None:
    execute("INSERT INTO kb_chunks (id, doc_id, ord, text, created_at) VALUES (?,?,?,?,?)",
            (uid(), doc_id, ord, text, now()))


def kb_docs() -> list[dict]:
    return query("SELECT * FROM kb_docs ORDER BY created_at DESC")


def kb_chunks() -> list[dict]:
    return query("""SELECT c.id, c.doc_id, c.ord, c.text, d.title, d.source
                    FROM kb_chunks c JOIN kb_docs d ON d.id = c.doc_id""")


def kb_delete(doc_id: str) -> None:
    execute("DELETE FROM kb_chunks WHERE doc_id = ?", (doc_id,))
    execute("DELETE FROM kb_docs WHERE id = ?", (doc_id,))
