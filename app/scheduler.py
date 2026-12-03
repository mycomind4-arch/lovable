"""Cron scheduler: tasks wake the same agent, unattended.

Triggers come from `schedules.build_trigger`, so cron, interval and one-time
tasks share one definition of "valid". The work itself lives in
`schedules.fire`, which handles overlap, retries, history and notifications.
"""

import threading

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from . import db

scheduler = BackgroundScheduler(daemon=True)
_started = False
_guard = threading.Lock()


def parse_cron(expression: str) -> CronTrigger:
    parts = expression.split()
    if len(parts) != 5:
        raise ValueError("cron must have 5 fields: minute hour day month weekday")
    minute, hour, day, month, weekday = parts
    return CronTrigger(minute=minute, hour=hour, day=day, month=month, day_of_week=weekday)


def _fire(workflow: dict) -> None:
    """Run one task now. Kept as the single entry point the scheduler and tests call."""
    from . import schedules

    schedules.execute(workflow["id"])


def _fire_with_retries(workflow_id: str) -> None:
    from . import schedules

    schedules.fire(workflow_id)


def reload_jobs() -> None:
    from . import schedules

    schedules.ensure()
    with _guard:
        for job in scheduler.get_jobs():
            job.remove()
        for workflow in db.list_workflows():
            if not workflow["enabled"]:
                continue
            try:
                trigger = schedules.build_trigger(
                    workflow.get("kind") or "cron", workflow.get("cron") or "", workflow.get("interval_minutes"),
                    workflow.get("run_at") or "", workflow.get("timezone") or "UTC")
            except ValueError:
                continue  # a bad row must not stop the others from being scheduled
            scheduler.add_job(
                _fire_with_retries,
                trigger=trigger,
                args=[workflow["id"]],
                id=workflow["id"],
                replace_existing=True,
                misfire_grace_time=300,
                coalesce=True,
                max_instances=1,
            )


def start() -> None:
    global _started
    if _started:
        return
    from . import schedules

    schedules.ensure()
    schedules.recover()
    scheduler.start()
    _started = True
    reload_jobs()
