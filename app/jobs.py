"""Background agent jobs: hand the agent a goal and keep chatting while it works.

`start()` returns at once with a job id. The job runs the full agent loop on a
worker thread in its own conversation, unattended, so the permission policy
decides what it may do (nothing needs, or waits for, a human). The caller can
poll, read the transcript, cancel, or collect the result later.

 * persisted: every job and its outcome survive a restart
 * bounded: at most `JOBS_MAX_CONCURRENT` run at once, the rest queue in order
 * cancellable: stop is cooperative, honoured at the next safe point
 * honest after a crash: a job that was running when the process died is marked
   `interrupted`, never left looking alive
 * visible: finishing a job drops a note in the inbox
"""

import threading
import time
from collections import deque

from . import db
from .config import cfg

STATES = ("queued", "running", "succeeded", "failed", "cancelled", "interrupted")
TERMINAL = {"succeeded", "failed", "cancelled", "interrupted"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  goal TEXT NOT NULL,
  status TEXT NOT NULL,
  conversation_id TEXT,
  parent_conversation_id TEXT,
  result TEXT,
  error TEXT,
  max_steps INTEGER,
  created_at TEXT NOT NULL,
  started_at TEXT,
  finished_at TEXT,
  cancel_requested INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS inbox (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  title TEXT NOT NULL,
  body TEXT NOT NULL,
  ref TEXT,
  read INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
"""

_lock = threading.RLock()
_ensured = False
_cancel: dict[str, threading.Event] = {}
_queue: deque = deque()
_running: set[str] = set()
_threads: dict[str, threading.Thread] = {}


def _ensure() -> None:
    global _ensured
    with _lock:
        if _ensured:
            return
        for statement in SCHEMA.strip().split(";"):
            if statement.strip():
                db.execute(statement)
        _ensured = True


def reset_cache() -> None:
    global _ensured
    with _lock:
        _ensured = False
        _cancel.clear()
        _queue.clear()
        _running.clear()
        _threads.clear()


def max_concurrent() -> int:
    try:
        return max(1, int(getattr(cfg, "jobs_max_concurrent", 3)))
    except (TypeError, ValueError):
        return 3


def is_job_conversation(conversation_id: str | None) -> bool:
    if not conversation_id:
        return False
    _ensure()
    return db.query_one("SELECT id FROM jobs WHERE conversation_id = ?", (conversation_id,)) is not None


def job_step_limit() -> int:
    try:
        return max(1, int(getattr(cfg, "jobs_max_steps", 60)))
    except (TypeError, ValueError):
        return 60


# ------------------------------------------------------------------- inbox

def notify(kind: str, title: str, body: str, ref: str = "") -> dict:
    _ensure()
    nid = db.uid()
    db.execute("INSERT INTO inbox (id, kind, title, body, ref, read, created_at) VALUES (?,?,?,?,?,0,?)",
               (nid, kind, title[:200], body[:4000], ref, db.now()))
    return db.query_one("SELECT * FROM inbox WHERE id = ?", (nid,))  # type: ignore[return-value]


def inbox(unread_only: bool = False, limit: int = 50) -> list[dict]:
    _ensure()
    where = "WHERE read = 0 " if unread_only else ""
    return db.query(f"SELECT * FROM inbox {where}ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,))


def mark_read(nid: str | None = None) -> int:
    _ensure()
    if nid:
        cur = db.execute("UPDATE inbox SET read = 1 WHERE id = ? AND read = 0", (nid,))
    else:
        cur = db.execute("UPDATE inbox SET read = 1 WHERE read = 0")
    return cur.rowcount


# -------------------------------------------------------------------- read

def get(job_id: str) -> dict | None:
    _ensure()
    return db.query_one("SELECT * FROM jobs WHERE id = ?", (job_id,))


def list_jobs(status: str | None = None, limit: int = 50) -> list[dict]:
    _ensure()
    if status:
        return db.query("SELECT * FROM jobs WHERE status = ? ORDER BY created_at DESC, rowid DESC LIMIT ?",
                        (status, limit))
    return db.query("SELECT * FROM jobs ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,))


def transcript(job_id: str, tail: int = 12) -> list[dict]:
    job = get(job_id)
    if not job or not job.get("conversation_id"):
        return []
    rows = db.list_messages(job["conversation_id"], 400)
    keep = [r for r in rows if r["role"] in ("assistant", "tool")][-max(1, tail):]
    return [{"role": r["role"], "name": r.get("name"), "content": (r["content"] or "")[:400]} for r in keep]


# ------------------------------------------------------------------- start

def start(goal: str, parent_conversation_id: str | None = None, max_steps: int | None = None) -> dict:
    """Queue a job and start it as soon as a slot is free."""
    _ensure()
    goal = (goal or "").strip()
    if not goal:
        raise ValueError("goal is required")
    if len(goal) > 8000:
        raise ValueError("goal is too long (8000 characters at most)")
    limit = job_step_limit()
    steps = min(int(max_steps or limit), limit)
    jid = db.uid()
    conv = db.create_conversation(title=f"job: {goal[:60]}")
    db.execute("INSERT INTO jobs (id, goal, status, conversation_id, parent_conversation_id, max_steps, created_at) "
               "VALUES (?,?,?,?,?,?,?)", (jid, goal, "queued", conv["id"], parent_conversation_id, steps, db.now()))
    with _lock:
        _cancel[jid] = threading.Event()
        _queue.append(jid)
    db.audit("job.start", f"{jid}: {goal[:120]}")
    _pump()
    return get(jid)  # type: ignore[return-value]


def _pump() -> None:
    """Start queued jobs while there is capacity."""
    with _lock:
        while _queue and len(_running) < max_concurrent():
            jid = _queue.popleft()
            job = get(jid)
            if not job or job["status"] != "queued":
                continue  # cancelled while waiting
            _running.add(jid)
            thread = threading.Thread(target=_run, args=(jid,), daemon=True, name=f"job-{jid}")
            _threads[jid] = thread
            thread.start()


def _run(jid: str) -> None:
    from . import agent

    job = get(jid)
    if not job:
        return
    stop = _cancel.setdefault(jid, threading.Event())
    db.execute("UPDATE jobs SET status = 'running', started_at = ? WHERE id = ? AND status = 'queued'",
               (db.now(), jid))
    status, result, error = "failed", "", ""
    try:
        prompt = ("You are running as a background job, unattended: nobody can answer questions or approve "
                  "tools, and the permission policy decides what you may do. If a step is refused, choose "
                  "another route or report exactly what was blocked. Finish with a clear summary of what "
                  "you did and the result.\n\nGoal: " + job["goal"])
        result = agent.run_agent(job["conversation_id"], prompt, interactive=False,
                                 should_stop=stop.is_set, max_steps=job["max_steps"])
        status = "succeeded"
        if result.startswith("Stopped after"):
            status, error = "failed", "ran out of steps before finishing"
    except agent.Cancelled:
        status, error = "cancelled", "cancelled by request"
    except Exception as exc:  # noqa: BLE001 - one bad job must not take the pool down
        status, error = "failed", f"{type(exc).__name__}: {exc}"
    finally:
        _finish(jid, status, result, error)


def _finish(jid: str, status: str, result: str, error: str) -> None:
    db.execute("UPDATE jobs SET status = ?, result = ?, error = ?, finished_at = ? WHERE id = ?",
               (status, (result or "")[:12000], error, db.now(), jid))
    job = get(jid) or {}
    db.audit("job.finish", f"{jid} {status}")
    headline = {"succeeded": "finished", "failed": "failed", "cancelled": "was cancelled"}.get(status, status)
    notify("job", f"Job {headline}: {(job.get('goal') or '')[:80]}",
           (result or error or "(no output)")[:1500], ref=jid)
    with _lock:
        _running.discard(jid)
        _threads.pop(jid, None)
        _cancel.pop(jid, None)
    _pump()


# ------------------------------------------------------------------ control

def cancel(job_id: str) -> dict:
    """Ask a job to stop. A queued job is cancelled at once; a running one at its next safe point."""
    _ensure()
    job = get(job_id)
    if not job:
        raise KeyError(job_id)
    if job["status"] in TERMINAL:
        return job
    if job["status"] == "queued":
        db.execute("UPDATE jobs SET status = 'cancelled', error = 'cancelled before it started', finished_at = ? "
                   "WHERE id = ? AND status = 'queued'", (db.now(), job_id))
        with _lock:
            try:
                _queue.remove(job_id)
            except ValueError:
                pass
            _cancel.pop(job_id, None)
        db.audit("job.cancel", job_id)
        return get(job_id)  # type: ignore[return-value]
    db.execute("UPDATE jobs SET cancel_requested = 1 WHERE id = ?", (job_id,))
    with _lock:
        event = _cancel.get(job_id)
    if event:
        event.set()
    db.audit("job.cancel", job_id)
    return get(job_id)  # type: ignore[return-value]


def wait(job_id: str, timeout: float = 30.0) -> dict | None:
    """Block until a job reaches a terminal state or the timeout passes."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = get(job_id)
        if job and job["status"] in TERMINAL:
            return job
        time.sleep(0.05)
    return get(job_id)


def recover() -> int:
    """Called once at startup: anything still 'running' belongs to a dead process."""
    _ensure()
    rows = db.query("SELECT id FROM jobs WHERE status IN ('running', 'queued')")
    for row in rows:
        db.execute("UPDATE jobs SET status = 'interrupted', error = 'the server restarted while this ran', "
                   "finished_at = ? WHERE id = ?", (db.now(), row["id"]))
    if rows:
        notify("job", f"{len(rows)} background job(s) were interrupted by a restart",
               "They were not finished. Start them again if you still need them.")
    return len(rows)


def stats() -> dict:
    _ensure()
    with _lock:
        running, queued = len(_running), len(_queue)
    return {"running": running, "queued": queued, "max_concurrent": max_concurrent(),
            "total": db.query_one("SELECT COUNT(*) AS n FROM jobs")["n"]}  # type: ignore[index]
