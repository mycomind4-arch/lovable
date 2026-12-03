"""Scheduled tasks: kinds, timezones, validation, overlap, retries, pause/resume,
history, notifications and restart recovery. Includes the real APScheduler firing.

    python tests/schedules_test.py
"""

import datetime as dt
import os
import pathlib
import sys
import tempfile
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
failures: list[str] = []
checks = 0


def check(label: str, condition: bool, detail: str = "") -> None:
    global checks
    checks += 1
    print(("  ok   " if condition else "  FAIL ") + label + ("" if condition else f" {detail[:400]}"))
    if not condition:
        failures.append(label)


def until(predicate, timeout: float = 10.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def main() -> int:
    workdir = pathlib.Path(tempfile.mkdtemp(prefix="sched-test-"))
    data = workdir / "data"
    data.mkdir()
    import sqlite3
    legacy = sqlite3.connect(str(data / "agent.db"))
    legacy.executescript("""
      CREATE TABLE workflows (id TEXT PRIMARY KEY, name TEXT NOT NULL, cron TEXT NOT NULL, prompt TEXT NOT NULL,
                              enabled INTEGER NOT NULL DEFAULT 1, last_run_at TEXT, created_at TEXT NOT NULL);
      CREATE TABLE runs (id TEXT PRIMARY KEY, workflow_id TEXT, conversation_id TEXT, status TEXT NOT NULL,
                         output TEXT, started_at TEXT NOT NULL, finished_at TEXT);
      INSERT INTO workflows VALUES ('legacy1','nightly report','0 3 * * *','please write a file',1,NULL,'2025-01-01T00:00:00Z');
      INSERT INTO runs VALUES ('oldrun','legacy1','c','success','done','2025-01-02T03:00:00Z','2025-01-02T03:00:05Z');
    """)
    legacy.commit()
    legacy.close()

    os.environ.update({
        "MOCK_LLM": "1", "GITHUB_TOKEN": "",
        "WORKSPACE": str(workdir / "workspace"), "DATA_DIR": str(data),
        "PUBLIC_DIR": str(workdir / "public"), "MCP_CONFIG": str(workdir / "no-mcp.json"),
        "APPROVAL_TIMEOUT": "2", "RATE_LIMIT_PER_MIN": "0", "AGENT_MODE": "ask",
    })
    sys.path.insert(0, str(ROOT))

    from app import db, jobs, llm, permissions, schedules, tools
    from app import scheduler as sched

    db.init_db()
    real_complete = llm.complete
    gate = threading.Event()
    entered: list[str] = []
    fail_budget = {"n": 0}
    lock = threading.Lock()

    def fake_complete(messages, tool_schemas, on_token=None, model=None):
        goal = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
        first_turn = not any(m["role"] == "tool" for m in messages)
        if "SLOW" in goal and first_turn:
            with lock:
                entered.append(goal)
            gate.wait(timeout=20)
        if "FLAKY" in goal and first_turn:
            with lock:
                if fail_budget["n"] > 0:
                    fail_budget["n"] -= 1
                    raise RuntimeError("transient failure")
        if "ALWAYSFAIL" in goal:
            raise RuntimeError("permanent failure")
        return real_complete(messages, tool_schemas, on_token=on_token, model=model)

    llm.complete = fake_complete
    schedules._sleep_minutes = lambda minutes: time.sleep(0.05)  # retries must not wait real minutes

    print("migration of an existing database")
    schedules.ensure()
    legacy_task = schedules.get("legacy1")
    check("a legacy workflow survives", legacy_task is not None and legacy_task["name"] == "nightly report")
    check("it defaults to a cron task in UTC", legacy_task["kind"] == "cron" and legacy_task["timezone"] == "UTC", str(legacy_task))
    check("and has a next run", legacy_task["next_run"] is not None and legacy_task["state"] == "scheduled")
    check("old run history survives with defaults", schedules.history("legacy1")[0]["id"] == "oldrun"
          and schedules.history("legacy1")[0]["attempt"] == 1)
    schedules.ensure()
    check("migrating twice is harmless", len(db.list_workflows()) == 1)
    legacy_out = tools.run("create_workflow", {"name": "legacy tool", "cron": "0 9 * * *", "prompt": "say hi"}, {})
    check("the legacy create_workflow tool still works", not legacy_out.startswith("ERROR"), legacy_out)
    legacy_row = schedules.find("legacy tool")
    check("and its task is a normal cron task with a next run", legacy_row is not None and legacy_row["kind"] == "cron"
          and legacy_row["next_run"] is not None, str(legacy_row))

    print("validation")
    def bad(label, **kw):
        base = {"name": "t", "prompt": "do it"}
        base.update(kw)
        try:
            schedules.create(**base)
            check(label, False)
        except ValueError:
            check(label, True)
    bad("empty name rejected", name=" ")
    bad("empty prompt rejected", prompt=" ")
    bad("oversized prompt rejected", prompt="x" * 9000)
    bad("unknown kind rejected", kind="weekly")
    bad("cron needs five fields", kind="cron", cron="* * *")
    bad("cron field out of range rejected", kind="cron", cron="99 * * * *")
    bad("interval must be positive", kind="interval", interval_minutes=0)
    bad("interval must be a number", kind="interval", interval_minutes="soon")
    bad("once needs a time", kind="once", run_at="")
    bad("once rejects non-ISO text", kind="once", run_at="next tuesday")
    bad("once rejects the past", kind="once", run_at="2020-01-01T00:00:00")
    bad("unknown timezone rejected", kind="cron", cron="0 8 * * *", timezone="Mars/Olympus")

    print("kinds and timezones")
    cron = schedules.create("morning", "write a file", "cron", cron="0 8 * * *", timezone="America/Los_Angeles")
    nxt = dt.datetime.fromisoformat(cron["next_run"])
    check("a cron task fires at 08:00 in ITS timezone", nxt.astimezone(dt.timezone(dt.timedelta(hours=-8))).hour in (8, 7) and
          nxt.utcoffset() is not None and nxt.hour in (8,), f"{cron['next_run']}")
    la = schedules.next_fire(cron)
    check("the instant is 08:00 Los Angeles local", la.astimezone(__import__("zoneinfo").ZoneInfo("America/Los_Angeles")).hour == 8, str(la))
    utc = schedules.create("morning utc", "x", "cron", cron="0 8 * * *", timezone="UTC")
    check("the same cron in UTC is a different instant", schedules.next_fire(utc) != la)
    every = schedules.create("poll", "check things", "interval", interval_minutes=15)
    check("an interval task is scheduled", every["state"] == "scheduled" and every["interval_minutes"] == 15, str(every))
    soon = (dt.datetime.now() + dt.timedelta(days=2)).replace(microsecond=0).isoformat()
    once = schedules.create("one shot", "write a file", "once", run_at=soon, timezone="America/Los_Angeles")
    check("a one-time task stores an absolute moment", "+" in once["run_at"] or "-" in once["run_at"][10:], once["run_at"])
    check("a naive run_at is read in the task's timezone",
          schedules.parse_run_at("2030-06-01T09:00:00", "America/Los_Angeles").utcoffset() == dt.timedelta(hours=-7))
    check("an explicit offset is respected", schedules.parse_run_at("2030-06-01T09:00:00+02:00", "UTC").utcoffset() == dt.timedelta(hours=2))
    check("Z means UTC", schedules.parse_run_at("2030-06-01T09:00:00Z").utcoffset() == dt.timedelta(0))
    check("retries are clamped to the maximum",
          schedules.create("clamp", "x", "interval", interval_minutes=5, max_retries=99)["max_retries"] == schedules.MAX_RETRIES)

    print("running a task")
    task = schedules.create("run me", "please write a file", "interval", interval_minutes=60)
    result = schedules.execute(task["id"])
    check("a run succeeds", result["status"] == "success" and "Mock model" in result["output"], str(result))
    runs = schedules.history(task["id"])
    check("it is recorded in history", len(runs) == 1 and runs[0]["status"] == "success" and runs[0]["attempt"] == 1)
    check("with a conversation to read", bool(runs[0]["conversation_id"]) and db.count_messages(runs[0]["conversation_id"]) > 2)
    after = schedules.get(task["id"])
    check("counters and last status update", after["run_count"] == 1 and after["last_status"] == "success" and after["fail_count"] == 0, str(after))
    check("a success is quiet by default", not any(n["ref"] == task["id"] for n in jobs.inbox()))
    loud = schedules.create("loud", "please write a file", "interval", interval_minutes=60, notify_on_success=True)
    schedules.execute(loud["id"])
    check("notify_on_success leaves an inbox note", any(n["ref"] == loud["id"] and "finished" in n["title"] for n in jobs.inbox()))

    print("unattended, so the policy decides")
    shell = schedules.create("shell job", "please run a shell command", "interval", interval_minutes=60)
    schedules.execute(shell["id"])
    convo = schedules.history(shell["id"])[0]["conversation_id"]
    texts = " ".join((m["content"] or "") for m in db.list_messages(convo, 50))
    check("a gated tool is refused with no human present", "needs a human" in texts, texts[-300:])
    permissions.add_rule("run_shell", "allow", r"^echo\b", scope="unattended")
    schedules.execute(shell["id"])
    convo = schedules.history(shell["id"])[0]["conversation_id"]
    texts = " ".join((m["content"] or "") for m in db.list_messages(convo, 50))
    check("an allow rule lets the same task run it", "hi from the mock model" in texts, texts[-300:])

    print("failures, retries and notices")
    failing = schedules.create("always fails", "ALWAYSFAIL please", "interval", interval_minutes=60)
    r = schedules.execute(failing["id"])
    check("a failing run is reported failed, not raised", r["status"] == "failed" and "permanent failure" in r["output"], str(r))
    check("with no retries a failure is announced",
          any(n["ref"] == failing["id"] and "failed" in n["title"] for n in jobs.inbox()))
    check("fail counter increments", schedules.get(failing["id"])["fail_count"] == 1)
    retrying = schedules.create("flaky", "FLAKY please write a file", "interval", interval_minutes=60, max_retries=2)
    fail_budget["n"] = 2
    inbox_before = len(jobs.inbox(limit=500))
    schedules.fire(retrying["id"])
    hist = schedules.history(retrying["id"], 10)
    check("it retried until it succeeded", [h["status"] for h in reversed(hist)] == ["failed", "failed", "success"], str([h["status"] for h in hist]))
    check("attempts are numbered", sorted(h["attempt"] for h in hist) == [1, 2, 3], str([h["attempt"] for h in hist]))
    check("retries are labelled as such", sum(1 for h in hist if h["trigger"] == "retry") == 2)
    check("a failure that was then retried successfully does not alarm the user",
          len(jobs.inbox(limit=500)) == inbox_before)
    hopeless = schedules.create("hopeless", "ALWAYSFAIL please", "interval", interval_minutes=60, max_retries=2)
    schedules.fire(hopeless["id"])
    hist = schedules.history(hopeless["id"], 10)
    check("retries are bounded by max_retries", len(hist) == 3 and all(h["status"] == "failed" for h in hist), str(len(hist)))
    check("exhausting retries announces the failure once",
          sum(1 for n in jobs.inbox(limit=500) if n["ref"] == hopeless["id"]) == 1)
    check("backoff grows with the attempt", schedules.execute(hopeless["id"], attempt=1)["retry_in_minutes"]
          < schedules.execute(hopeless["id"], attempt=2)["retry_in_minutes"])
    mid = schedules.create("pause mid retry", "ALWAYSFAIL please", "interval", interval_minutes=60, max_retries=5)
    schedules._sleep_minutes = lambda minutes: (schedules.pause(mid["id"]), time.sleep(0.05))[1]
    schedules.fire(mid["id"])
    check("pausing during backoff stops further retries", len(schedules.history(mid["id"], 20)) <= 2, str(len(schedules.history(mid["id"], 20))))
    schedules._sleep_minutes = lambda minutes: time.sleep(0.05)

    print("overlap")
    slow = schedules.create("slow", "SLOW work please", "interval", interval_minutes=1)
    first = threading.Thread(target=schedules.execute, args=(slow["id"],))
    first.start()
    check("the first run is underway", until(lambda: len(entered) == 1))
    check("the task shows as running", schedules.get(slow["id"])["state"] == "running")
    second = schedules.execute(slow["id"])
    check("a second firing is skipped, not stacked", second["status"] == "skipped", str(second))
    check("and the skip is recorded", any(h["status"] == "skipped" for h in schedules.history(slow["id"])))
    try:
        schedules.run_now(slow["id"])
        check("run_now refuses while running", False)
    except ValueError:
        check("run_now refuses while running", True)
    gate.set()
    first.join(timeout=15)
    check("the first run still completes", any(h["status"] == "success" for h in schedules.history(slow["id"])))
    check("afterwards it can run again", schedules.execute(slow["id"])["status"] == "success")

    print("pause, resume, update, delete")
    p = schedules.pause(every["id"])
    check("pausing", p["state"] == "paused" and p["next_run"] is None)
    check("a paused task is not in the live scheduler", every["id"] not in {j.id for j in sched.scheduler.get_jobs()})
    r = schedules.resume(every["id"])
    check("resuming", r["state"] == "scheduled" and r["next_run"] is not None)
    check("a resumed task is back in the live scheduler", every["id"] in {j.id for j in sched.scheduler.get_jobs()})
    check("pause by NAME works", schedules.pause("poll")["state"] == "paused")
    schedules.resume("poll")
    check("pausing an unknown task is a KeyError", _raises(KeyError, lambda: schedules.pause("nope")))
    u = schedules.update(every["id"], interval_minutes=30, prompt="check other things")
    check("update changes timing and prompt", u["interval_minutes"] == 30 and u["prompt"] == "check other things")
    check("update re-validates the whole task", _raises(ValueError, lambda: schedules.update(every["id"], interval_minutes=0)))
    check("a failed update changes nothing", schedules.get(every["id"])["interval_minutes"] == 30)
    k = schedules.update(every["id"], kind="cron", cron="30 6 * * *", timezone="Europe/London")
    check("update can switch kind and timezone", k["kind"] == "cron" and k["timezone"] == "Europe/London")
    check("update cannot set an empty prompt", _raises(ValueError, lambda: schedules.update(every["id"], prompt="  ")))
    check("update of an unknown task is a KeyError", _raises(KeyError, lambda: schedules.update("nope", prompt="x")))
    hist_before = len(schedules.history(task["id"]))
    check("delete removes the task", schedules.delete(task["id"]) and schedules.get(task["id"]) is None)
    check("but keeps its history", len(schedules.history(None, 500)) >= hist_before)
    check("deleting an unknown task is False", schedules.delete("nope") is False)

    print("a one-time task fires through the REAL scheduler, then retires itself")
    sched.start()
    soon = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=3)).replace(microsecond=0).isoformat()
    real_once = schedules.create("fires for real", "please write a file", "once", run_at=soon)
    check("it is registered with the live scheduler", real_once["id"] in {j.id for j in sched.scheduler.get_jobs()})
    check("it runs by itself at its moment", until(lambda: any(h["status"] == "success" for h in schedules.history(real_once["id"])), 15),
          str(schedules.history(real_once["id"])))
    check("a finished one-time task disables itself", until(lambda: schedules.get(real_once["id"])["enabled"] == 0, 5))
    check("and is no longer in the live scheduler", real_once["id"] not in {j.id for j in sched.scheduler.get_jobs()})
    check("its state reads as paused/finished rather than scheduled", schedules.get(real_once["id"])["state"] in ("paused", "finished"))
    check("a finished one-time task cannot be resumed into the past", _raises(ValueError, lambda: schedules.resume(real_once["id"])))
    sched.scheduler.shutdown(wait=False)

    print("restart recovery")
    ghost = db.create_conversation("ghost")
    db.execute("INSERT INTO runs (id, workflow_id, conversation_id, status, started_at) VALUES ('ghostrun','legacy1',?,'running',?)",
               (ghost["id"], db.now()))
    overdue = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)).isoformat()
    db.execute("INSERT INTO workflows (id, name, cron, prompt, enabled, created_at, kind, timezone, run_at) VALUES "
               "('late1','overdue once','-','please write a file',1,?, 'once','UTC',?)", (db.now(), overdue))
    ancient = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=72)).isoformat()
    db.execute("INSERT INTO workflows (id, name, cron, prompt, enabled, created_at, kind, timezone, run_at) VALUES "
               "('ancient1','way overdue once','-','please write a file',1,?, 'once','UTC',?)", (db.now(), ancient))
    summary = schedules.recover()
    check("a run left running by a dead process is closed out as interrupted", db.query_one("SELECT status FROM runs WHERE id='ghostrun'")["status"] == "interrupted")
    check("recover reports it", summary["interrupted"] >= 1, str(summary))
    check("an overdue one-time task within the window is caught up", summary["caught_up"] == 1, str(summary))
    check("and it runs", until(lambda: any(h["status"] == "success" for h in schedules.history("late1")), 15), str(schedules.history("late1")))
    check("catch-up runs are labelled", any(h["trigger"] == "catch-up" for h in schedules.history("late1")))
    check("a one-time task that is too old is not run", schedules.history("ancient1") == [])
    check("it is marked missed and disabled", schedules.get("ancient1")["last_status"] == "missed" and schedules.get("ancient1")["enabled"] == 0)
    check("and the user is told", any(n["ref"] == "ancient1" and "Missed" in n["title"] for n in jobs.inbox(limit=500)))
    check("recover is idempotent", schedules.recover()["interrupted"] == 0)

    print("tools")
    check("creating a schedule is high risk, reading is low",
          tools.risk_of("schedule_task") == "high" and tools.risk_of("update_schedule") == "high"
          and tools.risk_of("delete_schedule") == "high" and tools.risk_of("list_schedules") == "low"
          and tools.risk_of("schedule_history") == "low")
    check("pause/resume/run-now are medium", all(tools.risk_of(n) == "medium" for n in ("pause_schedule", "resume_schedule", "run_schedule_now")))
    out = tools.run("schedule_task", {"name": "tool made", "prompt": "write a file", "kind": "interval", "interval_minutes": 10}, {})
    check("schedule_task creates", out.startswith("scheduled.") and "every 10 min" in out, out)
    check("schedule_task reports validation errors", tools.run("schedule_task", {"name": "x", "prompt": "y", "kind": "cron", "cron": "bad"}, {}).startswith("ERROR"))
    listing = tools.run("list_schedules", {}, {})
    check("list shows state, next run and timezone", "tool made" in listing and "[scheduled]" in listing and "UTC" in listing, listing[:200])
    check("update_schedule tool", "updated." in tools.run("update_schedule", {"task": "tool made", "interval_minutes": 20}, {}))
    check("update_schedule tool reports errors", tools.run("update_schedule", {"task": "tool made", "interval_minutes": 0}, {}).startswith("ERROR"))
    check("pause_schedule tool", "paused." in tools.run("pause_schedule", {"task": "tool made"}, {}))
    check("resume_schedule tool", "resumed." in tools.run("resume_schedule", {"task": "tool made"}, {}))
    check("tools report an unknown task", all(tools.run(n, {"task": "ghost task"}, {}).startswith("ERROR")
                                               for n in ("pause_schedule", "resume_schedule", "delete_schedule", "run_schedule_now")))
    check("run_schedule_now tool starts it", tools.run("run_schedule_now", {"task": "tool made"}, {}).startswith("started"))
    until(lambda: any(h["trigger"] == "manual" and h["status"] == "success" for h in schedules.history("tool made")), 10)
    hist = tools.run("schedule_history", {"task": "tool made"}, {})
    check("schedule_history returns runs", '"status": "success"' in hist and '"trigger": "manual"' in hist, hist[:300])
    check("schedule_history for an unknown task errors", tools.run("schedule_history", {"task": "ghost task"}, {}).startswith("ERROR"))
    check("delete_schedule tool", tools.run("delete_schedule", {"task": "tool made"}, {}).startswith("deleted"))
    msgs: list = []
    from app import agent
    conv = db.create_conversation("policy")
    agent._execute([{"id": "c", "function": {"name": "schedule_task", "arguments": '{"name":"n","prompt":"p","kind":"interval","interval_minutes":5}'}}],
                   0, conv["id"], lambda *a: None, msgs, False)
    check("an unattended run cannot create schedules (no self-perpetuating tasks)", "needs a human" in msgs[-1]["content"], msgs[-1]["content"])

    print("stats and routes")
    stats = schedules.stats()
    check("stats add up", stats["tasks"] == stats["scheduled"] + stats["paused"] + stats["running"] + sum(
        1 for t in schedules.list_all() if t["state"] == "finished"), str(stats))
    from fastapi.testclient import TestClient

    from app import server
    client = TestClient(server.app)
    r = client.post("/api/schedules", json={"name": "api made", "prompt": "write a file", "kind": "interval", "interval_minutes": 5})
    check("POST /api/schedules creates", r.status_code == 200 and r.json()["name"] == "api made", r.text[:200])
    sid = r.json()["id"]
    check("POST rejects bad input with 400", client.post("/api/schedules", json={"name": "x", "prompt": "y", "kind": "once", "run_at": "bad"}).status_code == 400)
    check("GET lists it", any(t["id"] == sid for t in client.get("/api/schedules").json()["tasks"]))
    check("pause via API", client.post(f"/api/schedules/{sid}/pause").json()["state"] == "paused")
    check("resume via API", client.post(f"/api/schedules/{sid}/resume").json()["state"] == "scheduled")
    check("unknown action is a 400", client.post(f"/api/schedules/{sid}/explode").status_code == 400)
    check("unknown task is a 404", client.post("/api/schedules/nope/pause").status_code == 404)
    check("PATCH updates", client.patch(f"/api/schedules/{sid}", json={"interval_minutes": 9}).json()["interval_minutes"] == 9)
    check("history endpoint", client.get(f"/api/schedules/{sid}/history").status_code == 200)
    check("DELETE removes", client.delete(f"/api/schedules/{sid}").status_code == 200 and client.delete(f"/api/schedules/{sid}").status_code == 404)
    check("the legacy /api/workflows still lists tasks", isinstance(client.get("/api/workflows").json(), list))

    llm.complete = real_complete
    print()
    if failures:
        print(f"{len(failures)} of {checks} checks failed: {', '.join(failures)}")
        return 1
    print(f"all {checks} checks passed")
    return 0


def _raises(exc, fn) -> bool:
    try:
        fn()
    except exc:
        return True
    except Exception:  # noqa: BLE001
        return False
    return False


if __name__ == "__main__":
    raise SystemExit(main())
