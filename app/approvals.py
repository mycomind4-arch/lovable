"""Human-in-the-loop approval for risky tools.

Gating is by risk level as well as by name, so a newly registered tool that can
run code or delete data is covered without anyone remembering to add it to a
list. The agent loop calls `request()` before running a gated tool and blocks
until the user answers, the timeout passes, or the run has nobody watching it.
"""

import json
import threading

from . import db, tools
from .config import cfg

SCHEMA = """
CREATE TABLE IF NOT EXISTS approvals (
  id TEXT PRIMARY KEY,
  conversation_id TEXT,
  tool TEXT NOT NULL,
  args TEXT,
  status TEXT NOT NULL DEFAULT 'pending',
  created_at TEXT NOT NULL,
  decided_at TEXT,
  answer TEXT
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
            try:  # databases created before answers existed
                db.execute("ALTER TABLE approvals ADD COLUMN answer TEXT")
            except Exception:  # noqa: BLE001 - column already there
                pass
            _ensured = True


def needs_approval(tool_name: str) -> bool:
    if tool_name in cfg.approval_allow:
        return False
    if tool_name in cfg.require_approval:
        return True
    return tools.risk_of(tool_name) in cfg.gated_risks


def blocked_by_plan(tool_name: str) -> bool:
    return cfg.mode == "plan" and tools.is_mutating(tool_name)


def gate(tool_name: str) -> dict:
    """Describe how a tool is gated, for the UI and the health endpoint."""
    return {
        "tool": tool_name,
        "risk": tools.risk_of(tool_name),
        "approval": needs_approval(tool_name),
        "plan_blocked": blocked_by_plan(tool_name),
        "mode": cfg.mode,
    }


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
        db.audit("approval.decide", f"{row['tool']} -> {final}")
    event = None
    with _lock:
        event = _waiters.get(aid)
    if event:
        event.set()
    return get(aid)


def request(tool_name: str, args: dict, conversation_id: str | None, emit,
            interactive: bool = True) -> tuple[bool, str]:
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
    db.audit("approval.request", f"{tool_name} risk={tools.risk_of(tool_name)}")
    event = threading.Event()
    with _lock:
        _waiters[aid] = event

    emit("approval", {"id": aid, "tool": tool_name, "args": args,
                      "risk": tools.risk_of(tool_name), "timeout": cfg.approval_timeout})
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


def ask(question: str, conversation_id: str | None, emit, interactive: bool = True) -> str:
    """Ask the user a question and block until they answer."""
    if not interactive or not conversation_id:
        return ("ERROR: nobody is available to answer that question. Make a sensible assumption, "
                "say what you assumed, and carry on.")

    _ensure()
    aid = db.uid()
    db.execute(
        "INSERT INTO approvals (id, conversation_id, tool, args, status, created_at) VALUES (?,?,?,?,?,?)",
        (aid, conversation_id, "ask_user", json.dumps({"question": question}), "pending", db.now()),
    )
    event = threading.Event()
    with _lock:
        _waiters[aid] = event

    emit("question", {"id": aid, "question": question, "timeout": cfg.approval_timeout})
    signalled = event.wait(cfg.approval_timeout)
    with _lock:
        _waiters.pop(aid, None)

    row = get(aid)
    if not signalled or not row or row["status"] != "answered":
        decide(aid, False, status="expired")
        return "ERROR: no answer arrived in time. Make a sensible assumption and say what you assumed."
    return row.get("answer") or "(the user sent an empty answer)"


def answer(aid: str, text: str) -> dict | None:
    """Record a typed answer and wake the waiting question."""
    _ensure()
    if not get(aid):
        return None
    db.execute("UPDATE approvals SET status = 'answered', answer = ?, decided_at = ? WHERE id = ?",
               (text, db.now(), aid))
    event = None
    with _lock:
        event = _waiters.get(aid)
    if event:
        event.set()
    return get(aid)
