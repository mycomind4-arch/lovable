"""Tools for scheduling autonomous work and reading how it went.

Creating, changing and deleting a schedule is high risk: a schedule keeps
acting after the conversation ends. Reading history and status is low risk.
`create_workflow`, the original cron-only tool, still works.
"""

import json

from . import schedules
from .tools import tool


def _line(t: dict) -> str:
    when = {"cron": f"cron '{t['cron']}'", "interval": f"every {t.get('interval_minutes')} min",
            "once": f"once at {t.get('run_at')}"}.get(t.get("kind") or "cron", t.get("cron", ""))
    return (f"{t['id']}  [{t['state']}] {t['name']}  ({when}, {t.get('timezone') or 'UTC'})"
            f"  next: {t.get('next_run') or '-'}  last: {t.get('last_status') or '-'}")


def _find_or_error(ref: str):
    row = schedules.find(ref)
    return row, (None if row else f"ERROR: no scheduled task '{ref}'")


@tool("schedule_task",
      "Schedule work for yourself to do later without anyone present. kind is 'cron' (a 5-field cron), "
      "'interval' (every N minutes) or 'once' (at a time). Use the owner's timezone. The prompt is what you "
      "will be asked to do, so make it complete. Runs are unattended: the permission policy decides what they may do.",
      {"name": {"type": "string"},
       "prompt": {"type": "string", "description": "A complete, self-contained instruction."},
       "kind": {"type": "string", "enum": list(schedules.KINDS)},
       "cron": {"type": "string", "description": "For kind=cron, e.g. '0 8 * * 1-5' for 08:00 on weekdays."},
       "interval_minutes": {"type": "integer", "description": "For kind=interval."},
       "run_at": {"type": "string", "description": "For kind=once: ISO 8601, e.g. 2026-12-25T09:00:00."},
       "timezone": {"type": "string", "description": "IANA name, e.g. America/Los_Angeles. Default UTC."},
       "max_retries": {"type": "integer", "description": "Retries after a failed run, 0 to 5."},
       "notify_on_success": {"type": "boolean", "description": "Leave an inbox note when it finishes. Failures always do."}},
      ["name", "prompt"], risk="high", category="schedule")
def schedule_task(name: str, prompt: str, kind: str = "cron", cron: str = "", interval_minutes: int | None = None,
                  run_at: str = "", timezone: str = "UTC", max_retries: int = 0, notify_on_success: bool = False,
                  ctx=None) -> str:
    try:
        row = schedules.create(name, prompt, kind, cron, interval_minutes, run_at, timezone, max_retries,
                               notify_on_success=notify_on_success)
    except ValueError as exc:
        return f"ERROR: {exc}"
    return f"scheduled. {_line(row)}"


@tool("list_schedules", "List scheduled tasks with their state, next run time and last result.", {},
      risk="low", category="schedule")
def list_schedules(ctx=None) -> str:
    rows = schedules.list_all()
    return "\n".join(_line(r) for r in rows) or "no scheduled tasks"


@tool("schedule_history", "Show recent runs of one scheduled task (or all), with each run's status and output.",
      {"task": {"type": "string", "description": "Task id or name. Leave empty for all."},
       "limit": {"type": "integer"}}, risk="low", category="schedule")
def schedule_history(task: str = "", limit: int = 10, ctx=None) -> str:
    try:
        rows = schedules.history(task or None, max(1, min(int(limit or 10), 50)))
    except KeyError:
        return f"ERROR: no scheduled task '{task}'"
    if not rows:
        return "no runs yet"
    return json.dumps([{"run": r["id"], "task": r["workflow_id"], "status": r["status"], "attempt": r.get("attempt"),
                        "trigger": r.get("trigger"), "started": r["started_at"], "finished": r.get("finished_at"),
                        "output": (r.get("output") or "")[:500]} for r in rows], indent=2)


@tool("pause_schedule", "Pause a scheduled task without deleting it.",
      {"task": {"type": "string", "description": "Task id or name."}}, ["task"], risk="medium", category="schedule")
def pause_schedule(task: str, ctx=None) -> str:
    try:
        return f"paused. {_line(schedules.pause(task))}"
    except KeyError:
        return f"ERROR: no scheduled task '{task}'"


@tool("resume_schedule", "Resume a paused scheduled task.",
      {"task": {"type": "string"}}, ["task"], risk="medium", category="schedule")
def resume_schedule(task: str, ctx=None) -> str:
    try:
        return f"resumed. {_line(schedules.resume(task))}"
    except KeyError:
        return f"ERROR: no scheduled task '{task}'"
    except ValueError as exc:
        return f"ERROR: {exc}"


@tool("update_schedule", "Change a scheduled task's prompt, timing, timezone or retry policy.",
      {"task": {"type": "string"}, "name": {"type": "string"}, "prompt": {"type": "string"},
       "kind": {"type": "string", "enum": list(schedules.KINDS)}, "cron": {"type": "string"},
       "interval_minutes": {"type": "integer"}, "run_at": {"type": "string"}, "timezone": {"type": "string"},
       "max_retries": {"type": "integer"}, "notify_on_success": {"type": "boolean"}},
      ["task"], risk="high", category="schedule")
def update_schedule(task: str, ctx=None, **changes) -> str:
    try:
        return f"updated. {_line(schedules.update(task, **changes))}"
    except KeyError:
        return f"ERROR: no scheduled task '{task}'"
    except ValueError as exc:
        return f"ERROR: {exc}"


@tool("delete_schedule", "Delete a scheduled task and keep its run history.",
      {"task": {"type": "string"}}, ["task"], risk="high", category="schedule")
def delete_schedule(task: str, ctx=None) -> str:
    return f"deleted {task}" if schedules.delete(task) else f"ERROR: no scheduled task '{task}'"


@tool("run_schedule_now", "Run a scheduled task immediately in the background, without changing its schedule.",
      {"task": {"type": "string"}}, ["task"], risk="medium", category="schedule")
def run_schedule_now(task: str, ctx=None) -> str:
    try:
        started = schedules.run_now(task)
    except KeyError:
        return f"ERROR: no scheduled task '{task}'"
    except ValueError as exc:
        return f"ERROR: {exc}"
    return f"started '{started['name']}'. Read the outcome with schedule_history."
