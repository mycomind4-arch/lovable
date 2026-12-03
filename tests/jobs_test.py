"""Background jobs: start, poll, queue, cancel, recover, and obey the permission policy.

    python tests/jobs_test.py

The model is replaced by a gated fake so concurrency, queueing and cancellation
are deterministic: a job blocks on an Event the test controls.
"""

import json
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
    print(("  ok   " if condition else "  FAIL ") + label + ("" if condition else f" {detail[:300]}"))
    if not condition:
        failures.append(label)


def until(predicate, timeout: float = 8.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def main() -> int:
    workdir = pathlib.Path(tempfile.mkdtemp(prefix="jobs-test-"))
    os.environ.update({
        "MOCK_LLM": "1", "GITHUB_TOKEN": "",
        "WORKSPACE": str(workdir / "workspace"), "DATA_DIR": str(workdir / "data"),
        "PUBLIC_DIR": str(workdir / "public"), "MCP_CONFIG": str(workdir / "no-mcp.json"),
        "APPROVAL_TIMEOUT": "2", "RATE_LIMIT_PER_MIN": "0", "AGENT_MODE": "ask",
        "JOBS_MAX_CONCURRENT": "2",
    })
    sys.path.insert(0, str(ROOT))

    from app import agent, db, jobs, llm, permissions, tools

    db.init_db()
    real_complete = llm.complete
    gate = threading.Event()          # jobs whose goal contains "SLOW" wait on this
    entered: list[str] = []           # goals that reached the model
    lock = threading.Lock()

    def gated_complete(messages, tool_schemas, on_token=None, model=None):
        goal = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
        if "SLOW" in goal and not any(m["role"] == "tool" for m in messages):
            with lock:
                entered.append(goal)
            # Block until released, polling so an exiting test never hangs a thread forever.
            gate.wait(timeout=20)
        if "BOOM" in goal:
            raise RuntimeError("model exploded")
        if "LOOP" in goal:   # never finishes on its own: always asks for another tool call
            return "", [{"id": f"c{time.time_ns()}", "type": "function",
                         "function": {"name": "current_time", "arguments": "{}"}}], None
        return real_complete(messages, tool_schemas, on_token=on_token, model=model)

    llm.complete = gated_complete

    print("a simple job")
    job = jobs.start("please write a file for me")
    check("start returns immediately with an id", bool(job["id"]) and job["status"] in ("queued", "running", "succeeded"))
    done = jobs.wait(job["id"])
    check("the job completes", done["status"] == "succeeded", str(done))
    check("it produced a result", "Mock model" in (done["result"] or ""), str(done))
    check("it ran in its own conversation", done["conversation_id"] and db.count_messages(done["conversation_id"]) > 2)
    check("timestamps recorded", bool(done["started_at"]) and bool(done["finished_at"]))
    check("finishing leaves an inbox note", any(n["ref"] == job["id"] for n in jobs.inbox()))
    check("a job note says it finished", any("finished" in n["title"] for n in jobs.inbox() if n["ref"] == job["id"]))

    print("input validation")
    for bad in ("", "   "):
        try:
            jobs.start(bad)
            check("empty goal rejected", False)
        except ValueError:
            check("empty goal rejected", True)
    try:
        jobs.start("x" * 9000)
        check("oversized goal rejected", False)
    except ValueError:
        check("oversized goal rejected", True)

    print("concurrency cap and queueing")
    first = jobs.start("SLOW one")
    second = jobs.start("SLOW two")
    third = jobs.start("SLOW three")
    check("two jobs reach the model", until(lambda: len(entered) >= 2), str(entered))
    time.sleep(0.2)
    check("the cap holds: a third does not start", len(entered) == 2, str(entered))
    check("the third is queued", jobs.get(third["id"])["status"] == "queued", str(jobs.get(third["id"])))
    check("stats reflect it", jobs.stats()["running"] == 2 and jobs.stats()["queued"] == 1, str(jobs.stats()))

    print("cancelling")
    cancelled_queued = jobs.cancel(third["id"])
    check("a queued job is cancelled immediately", cancelled_queued["status"] == "cancelled")
    check("it never reaches the model", all("three" not in g for g in entered))
    running_cancel = jobs.cancel(first["id"])
    check("cancel of a running job is accepted", running_cancel["status"] in ("running", "cancelled"))
    gate.set()   # let the model call return; the loop sees the stop request at the next safe point
    check("the running job ends cancelled", until(lambda: jobs.get(first["id"])["status"] == "cancelled"),
          str(jobs.get(first["id"])))
    check("the other job is unaffected and finishes", jobs.wait(second["id"])["status"] == "succeeded",
          str(jobs.get(second["id"])))
    check("cancelling a finished job is a harmless no-op", jobs.cancel(second["id"])["status"] == "succeeded")
    try:
        jobs.cancel("nope")
        check("cancelling an unknown job errors", False)
    except KeyError:
        check("cancelling an unknown job errors", True)
    check("a freed slot lets queued work run again", jobs.wait(jobs.start("quick follow up")["id"])["status"] == "succeeded")

    print("failures stay contained")
    bad = jobs.wait(jobs.start("BOOM now")["id"])
    check("an exception marks the job failed", bad["status"] == "failed", str(bad))
    check("the error is recorded", "model exploded" in (bad["error"] or ""), str(bad))
    check("a failure does not poison the pool", jobs.wait(jobs.start("recover after boom")["id"])["status"] == "succeeded")
    check("a failure is announced", any("failed" in n["title"] for n in jobs.inbox() if n["ref"] == bad["id"]))

    print("step budget")
    looping = jobs.wait(jobs.start("LOOP forever", max_steps=4)["id"], timeout=15)
    check("a runaway job is stopped by its step limit", looping["status"] == "failed", str(looping))
    check("and says why", "steps" in (looping["error"] or ""), str(looping))
    capped = jobs.start("cap check", max_steps=10_000)
    check("a requested budget above the server limit is clamped", capped["max_steps"] <= jobs.job_step_limit())
    jobs.wait(capped["id"])

    print("the permission policy governs unattended jobs")
    refused = jobs.wait(jobs.start("please run a shell command")["id"])
    transcript = jobs.transcript(refused["id"], tail=10)
    check("a gated tool is refused with no human present",
          any("needs a human" in (m["content"] or "") for m in transcript), str(transcript))
    permissions.add_rule("run_shell", "allow", r"^echo\b", scope="unattended")
    allowed = jobs.wait(jobs.start("please run a shell command")["id"])
    transcript = jobs.transcript(allowed["id"], tail=10)
    check("an allow rule lets the same job run it",
          any("hi from the mock model" in (m["content"] or "") for m in transcript), str(transcript))

    print("tools")
    check("start_job is medium risk, status tools are read only",
          tools.risk_of("start_job") == "medium" and tools.risk_of("job_status") == "low"
          and tools.risk_of("job_result") == "low")
    out = tools.run("start_job", {"goal": "please write a file"}, {"conversation_id": "chat-1"})
    check("start_job returns an id", out.startswith("started job"), out)
    jid = out.split()[2]
    jobs.wait(jid)
    check("job_status reports the state", "succeeded" in tools.run("job_status", {"id": jid}, {}))
    check("job_result returns the output", "Mock model" in tools.run("job_result", {"id": jid}, {}))
    check("job_result on a missing id errors", tools.run("job_result", {"id": "nope"}, {}).startswith("ERROR"))
    check("list_jobs lists it", jid in tools.run("list_jobs", {}, {}))
    check("start_job rejects an empty goal", tools.run("start_job", {"goal": " "}, {}).startswith("ERROR"))
    slow = tools.run("start_job", {"goal": "SLOW tool path"}, {})
    sid = slow.split()[2]
    gate.clear()
    check("cancel_job tool works", "job" in tools.run("cancel_job", {"id": sid}, {}))
    gate.set()
    jobs.wait(sid)
    inside = jobs.start("please write a file")
    jobs.wait(inside["id"])
    nested = tools.run("start_job", {"goal": "spawn"}, {"conversation_id": inside["conversation_id"]})
    check("a job cannot start another job", nested.startswith("ERROR") and "cannot start another" in nested, nested)
    inbox_out = tools.run("read_inbox", {"unread_only": True, "mark_read": True}, {})
    check("read_inbox returns notes", inbox_out.startswith("["), inbox_out[:80])
    check("and marks them read", tools.run("read_inbox", {"unread_only": True}, {}) == "inbox is empty")

    print("recovery after a crash")
    ghost_conv = db.create_conversation("ghost")
    db.execute("INSERT INTO jobs (id, goal, status, conversation_id, created_at) VALUES (?,?,?,?,?)",
               ("ghost1", "was running", "running", ghost_conv["id"], db.now()))
    db.execute("INSERT INTO jobs (id, goal, status, conversation_id, created_at) VALUES (?,?,?,?,?)",
               ("ghost2", "was queued", "queued", ghost_conv["id"], db.now()))
    check("recover reports how many it fixed", jobs.recover() == 2)
    check("a dead running job is marked interrupted, not left alive", jobs.get("ghost1")["status"] == "interrupted")
    check("so is a dead queued job", jobs.get("ghost2")["status"] == "interrupted")
    check("the user is told", any("interrupted" in n["title"] for n in jobs.inbox()))
    check("recover is idempotent", jobs.recover() == 0)

    print("the chat is not blocked")
    gate.clear()
    long_job = jobs.start("SLOW background work")
    t0 = time.time()
    reply = agent.run_agent(db.create_conversation("foreground")["id"], "what time is it", interactive=False)
    check("foreground chat answers while a job is running", time.time() - t0 < 5 and "Mock model" in reply, reply)
    gate.set()
    jobs.wait(long_job["id"])

    llm.complete = real_complete
    json.dumps(jobs.stats())

    print()
    if failures:
        print(f"{len(failures)} of {checks} checks failed: {', '.join(failures)}")
        return 1
    print(f"all {checks} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
