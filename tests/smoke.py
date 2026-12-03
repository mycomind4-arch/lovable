"""End-to-end smoke test. Runs the real server against the scripted model.

    python tests/smoke.py

Exits non-zero on the first failure. Uses a throwaway database and workspace so
it never touches your real conversations.
"""

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
PORT = int(os.getenv("SMOKE_PORT", "8123"))
BASE = f"http://127.0.0.1:{PORT}"
failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  ok   {label}")
    else:
        print(f"  FAIL {label} {detail}")
        failures.append(label)


def chat(message: str, conversation_id: str | None = None) -> tuple[str, list[dict], str | None]:
    """Post a message, collect the SSE events, return (final_text, events, conv_id)."""
    events: list[dict] = []
    conv_id = conversation_id
    final = ""
    with requests.post(f"{BASE}/api/chat", json={"message": message, "conversation_id": conv_id},
                       stream=True, timeout=120) as resp:
        resp.raise_for_status()
        event_name = None
        for raw in resp.iter_lines(decode_unicode=True):
            if not raw:
                continue
            if raw.startswith("event:"):
                event_name = raw[6:].strip()
            elif raw.startswith("data:"):
                payload = json.loads(raw[5:].strip())
                if event_name == "conversation":
                    conv_id = payload["id"]
                elif event_name == "final":
                    final = payload["text"]
                events.append({"event": event_name, **payload})
    return final, events, conv_id


def tool_names(events: list[dict]) -> list[str]:
    return [e["name"] for e in events if e["event"] == "tool_start"]


def main() -> int:
    workdir = tempfile.mkdtemp(prefix="superagent-smoke-")
    env = {
        **os.environ,
        "MOCK_LLM": "1",
        "PORT": str(PORT),
        "DATA_DIR": str(Path(workdir) / "data"),
        "WORKSPACE": str(Path(workdir) / "workspace"),
    }
    server = subprocess.Popen([sys.executable, "-m", "app"], cwd=str(ROOT), env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        for _ in range(60):
            try:
                requests.get(f"{BASE}/api/health", timeout=1)
                break
            except requests.RequestException:
                time.sleep(0.5)
        else:
            print("server did not start")
            return 1

        print("health")
        health = requests.get(f"{BASE}/api/health", timeout=10).json()
        check("healthy", health["ok"] is True)
        check("tools registered", health["tools"] >= 15, str(health["tools"]))
        check("scheduler running", health["scheduler_running"] is True)

        print("agent loop")
        final, events, conv_id = chat("please write a file for me")
        check("tool executed", "write_file" in tool_names(events), str(tool_names(events)))
        check("final answer returned", bool(final), repr(final))
        check("tokens streamed", any(e["event"] == "token" for e in events))
        check("file created in workspace",
              (Path(env["WORKSPACE"]) / "mock_note.md").is_file())

        print("multi-turn history")
        final2, events2, _ = chat("what time is it", conv_id)
        check("second turn ran a tool", "current_time" in tool_names(events2), str(tool_names(events2)))
        rows = requests.get(f"{BASE}/api/conversations/{conv_id}/messages", timeout=10).json()
        roles = [r["role"] for r in rows]
        check("history persisted", roles.count("user") == 2 and "tool" in roles, str(roles))
        check("assistant replies persisted", roles.count("assistant") >= 2, str(roles))

        print("conversation titles")
        convs = requests.get(f"{BASE}/api/conversations", timeout=10).json()
        check("title taken from first message", convs[0]["title"].startswith("please write"), convs[0]["title"])

        print("memory")
        requests.post(f"{BASE}/api/memories", json={"content": "Prefers short answers."}, timeout=10)
        memories = requests.get(f"{BASE}/api/memories", timeout=10).json()
        check("memory stored", any("short answers" in m["content"] for m in memories))

        print("workflows")
        created = requests.post(f"{BASE}/api/workflows",
                                json={"name": "Morning brief", "cron": "0 8 * * *",
                                      "prompt": "Summarise what matters today."}, timeout=10)
        check("workflow created", created.status_code == 200, created.text[:200])
        bad = requests.post(f"{BASE}/api/workflows",
                            json={"name": "x", "cron": "nonsense", "prompt": "y"}, timeout=10)
        check("invalid cron rejected", bad.status_code == 400)
        check("workflow listed",
              any(w["name"] == "Morning brief" for w in requests.get(f"{BASE}/api/workflows", timeout=10).json()))

        print("skills + ui")
        skills = requests.get(f"{BASE}/api/skills", timeout=10).json()
        check("skills discovered", len(skills) >= 2, str(skills))
        page = requests.get(f"{BASE}/", timeout=10).text
        check("ui served", "Superagent" in page and "/api/chat" in page)

        print("tools, directly")
        sys.path.insert(0, str(ROOT))
        os.environ.update(env)
        from app import tools  # noqa: PLC0415 - after env is set

        ctx = {"depth": 0}
        out = tools.run("run_shell", {"command": "echo hello-from-shell"}, ctx)
        check("run_shell works", "hello-from-shell" in out, out[:120])
        out = tools.run("write_file", {"path": "sub/dir/file.txt", "content": "abc"}, ctx)
        check("write_file works", "Wrote" in out, out[:120])
        check("read_file works", tools.run("read_file", {"path": "sub/dir/file.txt"}, ctx) == "abc")
        check("grep works", "file.txt" in tools.run("grep", {"pattern": "abc"}, ctx))
        check("path escape blocked", "ERROR" in tools.run("read_file", {"path": "../../etc/passwd"}, ctx))
        record = json.loads(tools.run("entity_create", {"kind": "Lead", "data": {"name": "Ada"}}, ctx))
        check("entity created", record["name"] == "Ada")
        listed = tools.run("entity_list", {"kind": "Lead"}, ctx)
        check("entity listed", "Ada" in listed)
        check("skill loaded", "Web research" in tools.run("use_skill", {"name": "web-research"}, ctx))
        check("missing skill errors", "ERROR" in tools.run("use_skill", {"name": "nope"}, ctx))
        check("delegate depth guard",
              "ERROR" in tools.run("delegate", {"task": "x"}, {"depth": 5}))

        print("approvals")
        import threading

        from app import agent as agent_mod
        from app import approvals as approvals_mod
        from app import db as db_mod

        seen: list[dict] = []
        outcome: dict = {}

        def worker() -> None:
            outcome["value"] = approvals_mod.request(
                "run_shell", {"command": "echo x"}, "conv-test",
                lambda kind, data: seen.append(data), interactive=True)

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        for _ in range(50):
            if seen:
                break
            time.sleep(0.1)
        check("approval requested", bool(seen), str(seen))
        if seen:
            approvals_mod.decide(seen[0]["id"], True)
            thread.join(timeout=10)
            check("approved tool allowed", outcome.get("value", (False, ""))[0] is True, str(outcome))

        unattended = approvals_mod.request("run_shell", {}, None, lambda k, d: None, interactive=False)
        check("unattended run denied", unattended[0] is False and "human" in unattended[1], str(unattended))
        approved_rows = requests.get(f"{BASE}/api/approvals?status=approved", timeout=10).json()
        check("approval recorded", any(r["tool"] == "run_shell" for r in approved_rows))
        check("unknown approval 404",
              requests.post(f"{BASE}/api/approvals/nope", json={"approved": True}, timeout=10).status_code == 404)

        gated = db_mod.create_conversation("gating")
        agent_mod.run_agent(gated["id"], "please run shell", interactive=False)
        tool_output = " ".join(m["content"] or "" for m in db_mod.list_messages(gated["id"]) if m["role"] == "tool")
        check("agent loop enforces approval", "needs a human" in tool_output, tool_output[:160])

        print("inbound hooks")
        made = requests.post(f"{BASE}/api/hooks", timeout=10,
                             json={"slug": "deploy", "prompt_template": "Handle this: {{body}}", "secret": "s3cret"})
        check("hook created", made.status_code == 200, made.text[:200])
        check("hook rejects bad secret",
              requests.post(f"{BASE}/api/hooks/deploy", json={"x": 1}, timeout=10).status_code == 401)
        fired = requests.post(f"{BASE}/api/hooks/deploy", json={"x": 1}, timeout=90,
                              headers={"X-Hook-Secret": "s3cret"})
        check("hook ran the agent",
              fired.status_code == 200 and "Mock model" in (fired.json().get("reply") or ""), fired.text[:200])
        convs = requests.get(f"{BASE}/api/conversations", timeout=10).json()
        check("hook conversation created", any(c["title"].startswith("hook: deploy") for c in convs))

        print()
        if failures:
            print(f"{len(failures)} check(s) failed: {', '.join(failures)}")
            return 1
        print("all checks passed")
        return 0
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()


if __name__ == "__main__":
    raise SystemExit(main())
