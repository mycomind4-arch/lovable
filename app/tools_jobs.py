"""Tools for running work in the background and collecting it later."""

import json

from . import jobs
from .tools import tool


def _line(job: dict) -> str:
    return f"{job['id']}  {job['status']:<11} {job['goal'][:70]}"


@tool("start_job",
      "Run a goal in the background as its own unattended agent and return immediately with a job id. "
      "Use it for long or independent work (research, a build, a migration) so the conversation stays "
      "free. The job cannot ask questions, and the permission policy decides what it may run. "
      "Collect the outcome with job_status or job_result.",
      {"goal": {"type": "string", "description": "A complete, self-contained brief: goal, inputs, and what to return."},
       "max_steps": {"type": "integer", "description": "Optional cap on model turns."}},
      ["goal"], risk="medium", category="jobs")
def start_job(goal: str, max_steps: int | None = None, ctx=None) -> str:
    ctx = ctx or {}
    if jobs.is_job_conversation(ctx.get("conversation_id")):
        return "ERROR: a background job cannot start another job. Do the work inline."
    try:
        job = jobs.start(goal, ctx.get("conversation_id"), max_steps)
    except ValueError as exc:
        return f"ERROR: {exc}"
    return f"started job {job['id']} ({job['status']}). Check it with job_status(id='{job['id']}')."


@tool("job_status", "Check a background job: its state, and the last steps it took.",
      {"id": {"type": "string"}}, ["id"], risk="low", category="jobs")
def job_status(id: str, ctx=None) -> str:  # noqa: A002
    job = jobs.get(id)
    if not job:
        return f"ERROR: no job {id}"
    out = [f"job {job['id']}: {job['status']}", f"goal: {job['goal'][:300]}",
           f"started: {job.get('started_at') or 'not yet'}  finished: {job.get('finished_at') or 'not yet'}"]
    if job.get("error"):
        out.append(f"note: {job['error']}")
    recent = jobs.transcript(id, tail=5)
    if recent and job["status"] not in jobs.TERMINAL:
        out.append("latest activity:")
        out += [f"  {r['role']}{'/' + r['name'] if r.get('name') else ''}: {r['content'][:160]}" for r in recent]
    return "\n".join(out)


@tool("job_result", "Get the final result of a finished background job.",
      {"id": {"type": "string"}}, ["id"], risk="low", category="jobs")
def job_result(id: str, ctx=None) -> str:  # noqa: A002
    job = jobs.get(id)
    if not job:
        return f"ERROR: no job {id}"
    if job["status"] not in jobs.TERMINAL:
        return f"job {id} is still {job['status']}; check again later"
    return f"job {id} {job['status']}" + (f" ({job['error']})" if job.get("error") else "") \
        + "\n\n" + (job.get("result") or "(no output)")


@tool("list_jobs", "List background jobs, newest first.",
      {"status": {"type": "string", "enum": list(jobs.STATES)}}, risk="low", category="jobs")
def list_jobs(status: str = "", ctx=None) -> str:
    rows = jobs.list_jobs(status or None, 25)
    return "\n".join(_line(j) for j in rows) or "no jobs"


@tool("cancel_job", "Stop a background job. A running job stops at its next safe point.",
      {"id": {"type": "string"}}, ["id"], risk="medium", category="jobs")
def cancel_job(id: str, ctx=None) -> str:  # noqa: A002
    try:
        job = jobs.cancel(id)
    except KeyError:
        return f"ERROR: no job {id}"
    return f"job {id}: {job['status']}"


@tool("read_inbox", "Read notifications from finished background jobs and scheduled runs.",
      {"unread_only": {"type": "boolean"}, "mark_read": {"type": "boolean"}}, risk="low", category="jobs")
def read_inbox(unread_only: bool = True, mark_read: bool = False, ctx=None) -> str:
    rows = jobs.inbox(unread_only=unread_only, limit=20)
    if mark_read and rows:
        jobs.mark_read()
    return json.dumps([{"id": r["id"], "title": r["title"], "body": r["body"][:400], "ref": r["ref"],
                        "read": bool(r["read"])} for r in rows], indent=2) if rows else "inbox is empty"
