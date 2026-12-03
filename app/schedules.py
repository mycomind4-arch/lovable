"""Scheduled autonomous tasks: cron, interval and one-time, with the guard rails
an unattended agent needs.

This extends the original `workflows` table in place, so existing workflows,
the `create_workflow` tool and `/api/workflows` keep working. New on top:

 * kinds: `cron`, `interval` (every N minutes) and `once` (at a moment)
 * a timezone per task, so "8am" means the owner's 8am, not the server's
 * no overlap: a task still running when it fires again is skipped and recorded
 * bounded retries with backoff when a run fails
 * pause and resume without losing the schedule
 * a run history the agent and the user can read, with the output of each run
 * an inbox note when a run fails (always) or finishes (optionally)
 * restart safety: a run left `running` by a dead process becomes `interrupted`,
   and a one-time task whose moment passed while the server was down still runs
 * runs are unattended, so the permission policy decides what they may do
"""

import datetime as dt
import threading
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger

from . import db, jobs
from . import scheduler as sched

KINDS = ("cron", "interval", "once")
MIN_INTERVAL_MINUTES = 1
MAX_RETRIES = 5
MAX_NAME = 120
MAX_PROMPT = 8000
CATCH_UP_WINDOW_HOURS = 24

_COLUMNS = {
    "kind": "TEXT NOT NULL DEFAULT 'cron'",
    "timezone": "TEXT NOT NULL DEFAULT 'UTC'",
    "interval_minutes": "INTEGER",
    "run_at": "TEXT",
    "max_retries": "INTEGER NOT NULL DEFAULT 0",
    "retry_delay_minutes": "INTEGER NOT NULL DEFAULT 5",
    "notify_on_success": "INTEGER NOT NULL DEFAULT 0",
    "max_steps": "INTEGER",
    "next_run_at": "TEXT",
    "last_status": "TEXT",
    "run_count": "INTEGER NOT NULL DEFAULT 0",
    "fail_count": "INTEGER NOT NULL DEFAULT 0",
}
_RUN_COLUMNS = {"attempt": "INTEGER NOT NULL DEFAULT 1", "trigger": "TEXT NOT NULL DEFAULT 'schedule'"}

_lock = threading.RLock()
_ensured = False
_running: set[str] = set()


def ensure() -> None:
    """Migrate `workflows` and `runs` in place. Safe on old and new databases, and repeatable."""
    global _ensured
    with _lock:
        if _ensured:
            return
        for table, columns in (("workflows", _COLUMNS), ("runs", _RUN_COLUMNS)):
            have = {row["name"] for row in db.query(f"PRAGMA table_info({table})")}
            for name, ddl in columns.items():
                if name not in have:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
        _ensured = True


def reset_cache() -> None:
    global _ensured
    with _lock:
        _ensured = False
        _running.clear()


# --------------------------------------------------------------- validation

def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError, KeyError) as exc:
        raise ValueError(f"unknown timezone '{name}'. Use an IANA name such as America/Los_Angeles") from exc


def parse_run_at(text: str, tz_name: str = "UTC") -> dt.datetime:
    """Accept ISO 8601. A time with no offset is read in the task's timezone. Returns an aware datetime."""
    raw = (text or "").strip()
    if not raw:
        raise ValueError("run_at is required for a one-time task")
    try:
        when = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"run_at '{text}' is not an ISO 8601 time, e.g. 2026-12-25T09:00:00") from exc
    return when if when.tzinfo else when.replace(tzinfo=_zone(tz_name))


def build_trigger(kind: str, cron: str = "", interval_minutes: int | None = None, run_at: str = "",
                  timezone: str = "UTC"):
    zone = _zone(timezone)
    if kind == "cron":
        parts = (cron or "").split()
        if len(parts) != 5:
            raise ValueError("cron must have 5 fields: minute hour day month weekday")
        try:
            return CronTrigger(minute=parts[0], hour=parts[1], day=parts[2], month=parts[3],
                               day_of_week=parts[4], timezone=zone)
        except (ValueError, KeyError) as exc:
            raise ValueError(f"invalid cron expression: {exc}") from exc
    if kind == "interval":
        try:
            minutes = int(interval_minutes or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("interval_minutes must be a whole number") from exc
        if minutes < MIN_INTERVAL_MINUTES:
            raise ValueError(f"interval_minutes must be at least {MIN_INTERVAL_MINUTES}")
        return IntervalTrigger(minutes=minutes, timezone=zone)
    if kind == "once":
        return DateTrigger(run_date=parse_run_at(run_at, timezone))
    raise ValueError(f"kind must be one of {', '.join(KINDS)}")


def next_fire(row: dict) -> dt.datetime | None:
    """When this task will next run, or None when it will not (paused, finished or past)."""
    if not row.get("enabled"):
        return None
    try:
        trigger = build_trigger(row.get("kind") or "cron", row.get("cron") or "", row.get("interval_minutes"),
                                row.get("run_at") or "", row.get("timezone") or "UTC")
    except ValueError:
        return None
    now = dt.datetime.now(dt.timezone.utc)
    if (row.get("kind") or "cron") == "interval":
        base = _parse_iso(row.get("last_run_at")) or _parse_iso(row.get("created_at")) or now
        return trigger.get_next_fire_time(base, now)
    return trigger.get_next_fire_time(None, now)


def _parse_iso(text: str | None) -> dt.datetime | None:
    if not text:
        return None
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


# ------------------------------------------------------------------ create

def create(name: str, prompt: str, kind: str = "cron", cron: str = "", interval_minutes: int | None = None,
           run_at: str = "", timezone: str = "UTC", max_retries: int = 0, retry_delay_minutes: int = 5,
           notify_on_success: bool = False, max_steps: int | None = None) -> dict:
    ensure()
    name, prompt = (name or "").strip(), (prompt or "").strip()
    if not name:
        raise ValueError("name is required")
    if len(name) > MAX_NAME:
        raise ValueError(f"name is too long ({MAX_NAME} characters at most)")
    if not prompt:
        raise ValueError("prompt is required: say what to do when it fires")
    if len(prompt) > MAX_PROMPT:
        raise ValueError(f"prompt is too long ({MAX_PROMPT} characters at most)")
    kind = (kind or "cron").lower()
    build_trigger(kind, cron, interval_minutes, run_at, timezone)  # validates everything
    if kind == "once":
        when = parse_run_at(run_at, timezone)
        if when <= dt.datetime.now(dt.timezone.utc):
            raise ValueError("run_at is in the past. Pick a future time.")
        run_at = when.isoformat()
    retries = max(0, min(int(max_retries or 0), MAX_RETRIES))
    delay = max(1, min(int(retry_delay_minutes or 5), 1440))
    wid = db.uid()
    stored_cron = cron if kind == "cron" else (cron or "-")
    db.execute(
        "INSERT INTO workflows (id, name, cron, prompt, enabled, created_at, kind, timezone, interval_minutes, "
        "run_at, max_retries, retry_delay_minutes, notify_on_success, max_steps) VALUES (?,?,?,?,1,?,?,?,?,?,?,?,?,?)",
        (wid, name, stored_cron, prompt, db.now(), kind, timezone or "UTC",
         int(interval_minutes) if kind == "interval" else None, run_at if kind == "once" else None,
         retries, delay, 1 if notify_on_success else 0, max_steps))
    db.audit("schedule.create", f"{name} ({kind})")
    sched.reload_jobs()
    return get(wid)  # type: ignore[return-value]


def get(wid: str) -> dict | None:
    ensure()
    row = db.query_one("SELECT * FROM workflows WHERE id = ?", (wid,))
    return _decorate(row) if row else None


def find(id_or_name: str) -> dict | None:
    ensure()
    row = db.query_one("SELECT * FROM workflows WHERE id = ?", (id_or_name,)) or \
        db.query_one("SELECT * FROM workflows WHERE lower(name) = lower(?) ORDER BY created_at DESC", (id_or_name,))
    return _decorate(row) if row else None


def _decorate(row: dict) -> dict:
    upcoming = next_fire(row)
    out = dict(row)
    out["next_run"] = upcoming.isoformat() if upcoming else None
    out["state"] = ("paused" if not row.get("enabled")
                    else "running" if row["id"] in _running else "scheduled" if upcoming else "finished")
    return out


def list_all() -> list[dict]:
    ensure()
    return [_decorate(r) for r in db.query("SELECT * FROM workflows ORDER BY created_at DESC")]


# ----------------------------------------------------------------- control

def pause(wid: str) -> dict:
    ensure()
    if not find(wid):
        raise KeyError(wid)
    row = find(wid)
    db.execute("UPDATE workflows SET enabled = 0 WHERE id = ?", (row["id"],))  # type: ignore[index]
    db.audit("schedule.pause", row["name"])  # type: ignore[index]
    sched.reload_jobs()
    return get(row["id"])  # type: ignore[index,return-value]


def resume(wid: str) -> dict:
    ensure()
    row = find(wid)
    if not row:
        raise KeyError(wid)
    if (row.get("kind") == "once") and (_parse_iso(row.get("run_at")) or dt.datetime.max.replace(tzinfo=dt.timezone.utc)) \
            <= dt.datetime.now(dt.timezone.utc):
        raise ValueError("this one-time task's moment has passed. Create a new one, or use run_now.")
    db.execute("UPDATE workflows SET enabled = 1 WHERE id = ?", (row["id"],))
    db.audit("schedule.resume", row["name"])
    sched.reload_jobs()
    return get(row["id"])  # type: ignore[return-value]


def update(wid: str, **changes) -> dict:
    """Change a task's prompt, timing or retry policy. The task is re-validated as a whole."""
    ensure()
    row = find(wid)
    if not row:
        raise KeyError(wid)
    merged = {
        "name": row["name"], "prompt": row["prompt"], "kind": row.get("kind") or "cron",
        "cron": row["cron"] if row["cron"] != "-" else "", "interval_minutes": row.get("interval_minutes"),
        "run_at": row.get("run_at") or "", "timezone": row.get("timezone") or "UTC",
        "max_retries": row.get("max_retries") or 0, "retry_delay_minutes": row.get("retry_delay_minutes") or 5,
        "notify_on_success": bool(row.get("notify_on_success")), "max_steps": row.get("max_steps"),
    }
    for key, value in changes.items():
        if key in merged and value is not None:
            merged[key] = value
    if not merged["name"].strip() or not merged["prompt"].strip():
        raise ValueError("name and prompt cannot be empty")
    if len(merged["prompt"]) > MAX_PROMPT or len(merged["name"]) > MAX_NAME:
        raise ValueError("name or prompt is too long")
    kind = str(merged["kind"]).lower()
    build_trigger(kind, merged["cron"], merged["interval_minutes"], merged["run_at"], merged["timezone"])
    run_at = merged["run_at"]
    if kind == "once":
        when = parse_run_at(run_at, merged["timezone"])
        if when <= dt.datetime.now(dt.timezone.utc):
            raise ValueError("run_at is in the past. Pick a future time.")
        run_at = when.isoformat()
    db.execute(
        "UPDATE workflows SET name = ?, prompt = ?, kind = ?, cron = ?, interval_minutes = ?, run_at = ?, timezone = ?, "
        "max_retries = ?, retry_delay_minutes = ?, notify_on_success = ?, max_steps = ? WHERE id = ?",
        (merged["name"].strip(), merged["prompt"].strip(), kind, merged["cron"] or "-",
         int(merged["interval_minutes"]) if kind == "interval" else None, run_at if kind == "once" else None,
         merged["timezone"], max(0, min(int(merged["max_retries"]), MAX_RETRIES)),
         max(1, min(int(merged["retry_delay_minutes"]), 1440)), 1 if merged["notify_on_success"] else 0,
         merged["max_steps"], row["id"]))
    db.audit("schedule.update", merged["name"])
    sched.reload_jobs()
    return get(row["id"])  # type: ignore[return-value]


def delete(wid: str) -> bool:
    ensure()
    row = find(wid)
    if not row:
        return False
    db.execute("DELETE FROM workflows WHERE id = ?", (row["id"],))
    db.audit("schedule.delete", row["name"])
    sched.reload_jobs()
    return True


# --------------------------------------------------------------------- run

def history(wid: str | None = None, limit: int = 20) -> list[dict]:
    ensure()
    if wid:
        row = find(wid)
        if not row:
            raise KeyError(wid)
        return db.query("SELECT * FROM runs WHERE workflow_id = ? ORDER BY started_at DESC, rowid DESC LIMIT ?",
                        (row["id"], limit))
    return db.query("SELECT * FROM runs ORDER BY started_at DESC, rowid DESC LIMIT ?", (limit,))


def _record_run(workflow: dict, status: str, output: str, attempt: int, trigger: str,
                conversation_id: str | None = None) -> str:
    rid = db.start_run(workflow["id"], conversation_id or "")
    db.execute("UPDATE runs SET attempt = ?, trigger = ? WHERE id = ?", (attempt, trigger, rid))
    db.finish_run(rid, status, output)
    return rid


def execute(wid: str, trigger: str = "schedule", attempt: int = 1) -> dict:
    """Run one task now. Returns {"status", "output", "run_id", "retry_in_minutes"}.

    status is success, failed or skipped. Never raises for a task failure, so the scheduler
    thread survives anything a run does.
    """
    ensure()
    workflow = db.query_one("SELECT * FROM workflows WHERE id = ?", (wid,))
    if not workflow:
        return {"status": "failed", "output": "task no longer exists", "run_id": None, "retry_in_minutes": None}

    with _lock:
        if wid in _running:
            rid = _record_run(workflow, "skipped", "the previous run was still going when this one was due", attempt, trigger)
            db.audit("schedule.skip", workflow["name"])
            return {"status": "skipped", "output": "previous run still running", "run_id": rid, "retry_in_minutes": None}
        _running.add(wid)

    from . import agent

    conversation = db.create_conversation(title=f"{workflow['name']} (scheduled)")
    rid = db.start_run(wid, conversation["id"])
    db.execute("UPDATE runs SET attempt = ?, trigger = ? WHERE id = ?", (attempt, trigger, rid))
    db.mark_workflow_run(wid)
    status, output = "failed", ""
    try:
        prompt = ("You are running as a scheduled task, unattended: nobody can answer questions or approve tools, "
                  "and the permission policy decides what you may do. If a step is refused, choose another route "
                  "or report exactly what was blocked. End with a short summary of what you did and found.\n\n"
                  f"Task: {workflow['prompt']}")
        output = agent.run_agent(conversation["id"], prompt, interactive=False,
                                 max_steps=workflow.get("max_steps") or None)
        status = "success"
        if output.startswith("Stopped after"):
            status = "failed"
    except Exception as exc:  # noqa: BLE001 - a bad run must never kill the scheduler thread
        output = f"{type(exc).__name__}: {exc}"
    finally:
        with _lock:
            _running.discard(wid)

    db.finish_run(rid, status, output)
    fresh = db.query_one("SELECT * FROM workflows WHERE id = ?", (wid,)) or workflow
    counts = ("run_count = run_count + 1" + (", fail_count = fail_count + 1" if status == "failed" else ""))
    db.execute(f"UPDATE workflows SET last_status = ?, {counts} WHERE id = ?", (status, wid))

    retry_in = None
    if status == "failed" and attempt <= int(fresh.get("max_retries") or 0):
        # Linear backoff: the delay grows with each attempt, capped at a day.
        retry_in = min(int(fresh.get("retry_delay_minutes") or 5) * attempt, 1440)

    if status == "failed" and retry_in is None:
        jobs.notify("schedule", f"Scheduled task failed: {workflow['name'][:80]}",
                    (output or "(no output)")[:1500], ref=wid)
    elif status == "success" and fresh.get("notify_on_success"):
        jobs.notify("schedule", f"Scheduled task finished: {workflow['name'][:80]}", (output or "")[:1500], ref=wid)

    if (fresh.get("kind") or "cron") == "once" and retry_in is None:
        db.execute("UPDATE workflows SET enabled = 0 WHERE id = ?", (wid,))
        sched.reload_jobs()
    return {"status": status, "output": output, "run_id": rid, "retry_in_minutes": retry_in}


def run_now(wid: str) -> dict:
    """Start a task immediately in the background, without changing its schedule."""
    ensure()
    row = find(wid)
    if not row:
        raise KeyError(wid)
    if row["id"] in _running:
        raise ValueError("this task is already running")
    threading.Thread(target=fire, args=(row["id"], "manual"), daemon=True, name=f"sched-{row['id']}").start()
    return {"started": row["id"], "name": row["name"]}


def fire(wid: str, trigger: str = "schedule") -> None:
    """Scheduler entry point: execute, and schedule a retry when the policy asks for one."""
    attempt = 1
    while True:
        result = execute(wid, trigger if attempt == 1 else "retry", attempt)
        delay = result.get("retry_in_minutes")
        if result["status"] != "failed" or delay is None:
            return
        attempt += 1
        _sleep_minutes(delay)
        if not db.query_one("SELECT id FROM workflows WHERE id = ? AND enabled = 1", (wid,)):
            return  # paused or deleted while waiting to retry


def _sleep_minutes(minutes: float) -> None:
    time.sleep(minutes * 60)


# ---------------------------------------------------------------- recovery

def recover() -> dict:
    """At startup: close out runs a dead process left open, and run overdue one-time tasks."""
    ensure()
    stale = db.query("SELECT id FROM runs WHERE status = 'running'")
    for row in stale:
        db.execute("UPDATE runs SET status = 'interrupted', output = 'the server restarted during this run', "
                   "finished_at = ? WHERE id = ?", (db.now(), row["id"]))
    caught_up = 0
    now = dt.datetime.now(dt.timezone.utc)
    for row in db.query("SELECT * FROM workflows WHERE enabled = 1 AND kind = 'once'"):
        when = _parse_iso(row.get("run_at"))
        if not when or when > now:
            continue
        if now - when <= dt.timedelta(hours=CATCH_UP_WINDOW_HOURS):
            threading.Thread(target=fire, args=(row["id"], "catch-up"), daemon=True).start()
            caught_up += 1
        else:
            db.execute("UPDATE workflows SET enabled = 0, last_status = 'missed' WHERE id = ?", (row["id"],))
            jobs.notify("schedule", f"Missed one-time task: {row['name'][:80]}",
                        f"It was due {row['run_at']} and the server was down for more than "
                        f"{CATCH_UP_WINDOW_HOURS} hours, so it was not run.", ref=row["id"])
    if stale:
        jobs.notify("schedule", f"{len(stale)} scheduled run(s) were interrupted by a restart",
                    "They were not finished. The next scheduled time will run normally.")
    return {"interrupted": len(stale), "caught_up": caught_up}


def stats() -> dict:
    ensure()
    rows = list_all()
    return {"tasks": len(rows), "scheduled": sum(1 for r in rows if r["state"] == "scheduled"),
            "paused": sum(1 for r in rows if r["state"] == "paused"),
            "running": sum(1 for r in rows if r["state"] == "running")}
