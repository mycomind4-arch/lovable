"""Cron scheduler: workflows wake the same agent, unattended."""

import threading

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from . import db
from .config import cfg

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
    from .agent import run_agent

    conversation = db.create_conversation(title=f"{workflow['name']} (scheduled)")
    run_id = db.start_run(workflow["id"], conversation["id"])
    db.mark_workflow_run(workflow["id"])
    try:
        output = run_agent(conversation["id"], workflow["prompt"])
        db.finish_run(run_id, "success", output)
    except Exception as exc:  # noqa: BLE001 - a failed run must not kill the scheduler
        db.finish_run(run_id, "failed", f"{type(exc).__name__}: {exc}")


def reload_jobs() -> None:
    with _guard:
        for job in scheduler.get_jobs():
            job.remove()
        for workflow in db.list_workflows():
            if not workflow["enabled"]:
                continue
            try:
                trigger = parse_cron(workflow["cron"])
            except ValueError:
                continue
            scheduler.add_job(
                _fire,
                trigger=trigger,
                args=[workflow],
                id=workflow["id"],
                replace_existing=True,
                misfire_grace_time=300,
            )


def start() -> None:
    global _started
    if _started:
        return
    scheduler.start()
    _started = True
    reload_jobs()
