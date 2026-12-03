"""Human-in-the-loop approval for risky tools.

The agent loop calls `request()` before running a tool listed in
REQUIRE_APPROVAL and blocks until the user answers, the timeout passes, or the
run has nobody watching it.
"""

import json
import threading

from . import db
from .config import cfg

SCHEMA = """
CREATE TABLE IF NOT EXISTS approvals (
  id TEXT PRIMARY KEY,
  conversation_id TEXT,
  tool TEXT NOT NULL,
  args TEXT,
  status TEXT NOT NULL DEFAULT 'pending',
  created_at TEXT NOT NULL,
  decided_at TEXT
)
"""

_ensured = False
_waiters: dict[str, threading.Event] = {}
_lock = threading.Lock()


def _ensure() -> None:
    global _ensured
    with _lock:
        if not _ensured:
            db.execute(SCHEMA)
            _ensured = True


def needs_approval(tool_name: str) -> bool:
    return tool_name in cfg.require_approval


def get(aid: str) -> dict | None:
    _ensure()
    row = db.query_one("SELECT * FROM approvals WHERE id = ?", (aid,))
    if row:
        row["args"] = json.loads(row["args"]) if row["args"] else {}
    return row


def list_approvals(status: str | None = "pending") -> list[dict]:
    _ensure()
    if status:
        rows = db.query("SELECT * FROM approvals WHERE status = ? ORDER BY created_at DESC LIMIT 50", (status,))
    else:
        rows = db.query("SELECT * FROM approvals ORDER BY created_at DESC LIMIT 50")
    for row in rows:
        row["args"] = json.loads(row["args"]) if row["args"] else {}
    return rows


def decide(aid: str, approved: bool, status: str | None = None) -> dict | None:
    """Record a decision and wake the waiting tool call."""
    _ensure()
    row = get(aid)
    if not row:
        return None
    final = status or ("approved" if approved else "denied")
    if row["status"] == "pending":
        db.execute("UPDATE approvals SET status = ?, decided_at = ? WHERE id = ?", (final, db.now(), aid))
    event = None
    with _lock:
        event = _waiters.get(aid)
    if event:
        event.set()
    return get(aid)


def request(tool_name: str, args: dict, conversation_id: str | None, emit, interactive: bool = True) -> tuple[bool, str]:
    """Block until the tool is allowed. Returns (allowed, error_message)."""
    if not interactive or not conversation_id:
        return False, (f"ERROR: {tool_name} needs a human to approve it and nobody is watching this run. "
                       "Ask the user to run it in chat.")

    _ensure()
    aid = db.uid()
    db.execute(
        "INSERT INTO approvals (id, conversation_id, tool, args, status, created_at) VALUES (?,?,?,?,?,?)",
        (aid, conversation_id, tool_name, json.dumps(args, default=str), "pending", db.now()),
    )
    event = threading.Event()
    with _lock:
        _waiters[aid] = event

    emit("approval", {"id": aid, "tool": tool_name, "args": args, "timeout": cfg.approval_timeout})
    signalled = event.wait(cfg.approval_timeout)
    with _lock:
        _waiters.pop(aid, None)

    row = get(aid)
    status = row["status"] if row else "pending"
    if not signalled or status == "pending":
        decide(aid, False, status="expired")
        return False, f"ERROR: approval for {tool_name} timed out after {cfg.approval_timeout}s."
    if status == "approved":
        return True, ""
    return False, f"ERROR: the user denied permission to run {tool_name}."
