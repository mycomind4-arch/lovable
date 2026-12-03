"""End-to-end walk through the whole product surface.

    python tests/e2e.py

Starts the real server against the scripted model and exercises every public
route plus the typed schemas, printing a pass/fail report at the end.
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
PORT = int(os.getenv("E2E_PORT", "8127"))
BASE = f"http://127.0.0.1:{PORT}"
failures: list[str] = []
checks = 0


def check(label: str, condition: bool, detail: str = "") -> None:
    global checks
    checks += 1
    print(("  ok   " if condition else "  FAIL ") + label + ("" if condition else f" {detail}"))
    if not condition:
        failures.append(label)


def chat(message: str, conversation_id: str | None = None) -> tuple[str, list[str], str | None]:
    names: list[str] = []
    final = ""
    conv_id = conversation_id
    with requests.post(f"{BASE}/api/chat", json={"message": message, "conversation_id": conv_id},
                       stream=True, timeout=120) as resp:
        resp.raise_for_status()
        event = None
        for raw in resp.iter_lines(decode_unicode=True):
            if not raw:
                continue
            if raw.startswith("event:"):
                event = raw[6:].strip()
            elif raw.startswith("data:"):
                payload = json.loads(raw[5:].strip())
                if event == "conversation":
                    conv_id = payload["id"]
                elif event == "tool_start":
                    names.append(payload["name"])
                elif event == "final":
                    final = payload["text"]
    return final, names, conv_id


def main() -> int:
    workdir = tempfile.mkdtemp(prefix="superagent-e2e-")
    env = {
        **os.environ,
        "MOCK_LLM": "1",
        "PORT": str(PORT),
        "MODEL": "mock-fast",
        "MODEL_OPTIONS": "mock-fast,mock-deep",
        "DATA_DIR": str(Path(workdir) / "data"),
        "WORKSPACE": str(Path(workdir) / "workspace"),
        "MCP_CONFIG": str(Path(workdir) / "no-mcp.json"),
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

        print("1. health")
        health = requests.get(f"{BASE}/api/health", timeout=10).json()
        check("healthy", health["ok"] is True)
        check("tools registered", health["tools"] >= 21, str(health["tools"]))
        check("model options exposed", health["model_options"] == ["mock-fast", "mock-deep"], str(health["model_options"]))
        check("mcp reported", isinstance(health["mcp"], dict))

        print("2. a turn with a tool call")
        final, names, conv_id = chat("please write a file for me")
        check("tool ran", "write_file" in names, str(names))
        check("answer returned", bool(final), repr(final))

        print("3. history on the next turn")
        final2, names2, _ = chat("what time is it", conv_id)
        check("second tool ran", "current_time" in names2, str(names2))
        rows = requests.get(f"{BASE}/api/conversations/{conv_id}/messages", timeout=10).json()
        check("transcript persisted", sum(1 for r in rows if r["role"] == "user") == 2, str(len(rows)))

        print("4. model router")
        convs = requests.get(f"{BASE}/api/conversations", timeout=10).json()
        check("conversation reports its model", convs[0].get("model") == "mock-fast", str(convs[0].get("model")))
        switched = requests.post(f"{BASE}/api/conversations/{conv_id}/model", json={"model": "mock-deep"}, timeout=10)
        check("switch accepted", switched.status_code == 200, switched.text[:150])
        again = requests.get(f"{BASE}/api/conversations", timeout=10).json()
        check("switch persisted", again[0]["model"] == "mock-deep", str(again[0].get("model")))
        check("unknown model rejected",
              requests.post(f"{BASE}/api/conversations/{conv_id}/model", json={"model": "nope"}, timeout=10).status_code == 400)

        print("5. memory")
        made = requests.post(f"{BASE}/api/memories", json={"content": "Likes terse answers.", "kind": "preference"}, timeout=10)
        check("memory saved", made.status_code == 200)
        mid = made.json()["id"]
        check("memory listed", any(m["id"] == mid for m in requests.get(f"{BASE}/api/memories", timeout=10).json()))
        requests.delete(f"{BASE}/api/memories/{mid}", timeout=10)
        check("memory deleted", not any(m["id"] == mid for m in requests.get(f"{BASE}/api/memories", timeout=10).json()))

        print("6. scheduled workflows")
        wf = requests.post(f"{BASE}/api/workflows", timeout=10,
                           json={"name": "Nightly sweep", "cron": "0 3 * * *", "prompt": "Check the queue."})
        check("workflow created", wf.status_code == 200, wf.text[:150])
        wid = wf.json()["id"]
        check("workflow listed", any(w["id"] == wid for w in requests.get(f"{BASE}/api/workflows", timeout=10).json()))
        requests.delete(f"{BASE}/api/workflows/{wid}", timeout=10)
        check("workflow deleted", not any(w["id"] == wid for w in requests.get(f"{BASE}/api/workflows", timeout=10).json()))

        print("7. inbound hooks")
        hook = requests.post(f"{BASE}/api/hooks", timeout=10,
                             json={"slug": "ci", "prompt_template": "Build event: {{body}}", "secret": "k"})
        check("hook created", hook.status_code == 200, hook.text[:150])
        check("bad secret rejected",
              requests.post(f"{BASE}/api/hooks/ci", json={}, timeout=10).status_code == 401)
        fired = requests.post(f"{BASE}/api/hooks/ci", json={"status": "failed"}, timeout=90,
                              headers={"X-Hook-Secret": "k"})
        check("hook woke the agent", fired.status_code == 200 and "Mock model" in (fired.json().get("reply") or ""),
              fired.text[:150])
        requests.delete(f"{BASE}/api/hooks/ci", timeout=10)
        check("hook deleted", requests.get(f"{BASE}/api/hooks", timeout=10).json() == [])

        print("8. approvals")
        check("pending list works", isinstance(requests.get(f"{BASE}/api/approvals", timeout=10).json(), list))
        check("unknown approval 404",
              requests.post(f"{BASE}/api/approvals/nope", json={"approved": True}, timeout=10).status_code == 404)

        print("9. skills and ui")
        check("skills listed", len(requests.get(f"{BASE}/api/skills", timeout=10).json()) >= 2)
        page = requests.get(f"{BASE}/", timeout=10).text
        check("ui served", "Superagent" in page and "modelSelect" in page)

        print("10. typed schemas")
        sys.path.insert(0, str(ROOT))
        os.environ.update(env)
        from app import tools  # noqa: PLC0415 - env must be set first

        ctx = {"depth": 0}
        good = tools.run("entity_create", {"kind": "Lead", "data": {"name": "Ada", "stage": "qualified", "value": 1200}}, ctx)
        check("valid record accepted", '"name": "Ada"' in good, good[:150])
        check("missing required rejected",
              tools.run("entity_create", {"kind": "Lead", "data": {"email": "a@b.c"}}, ctx).startswith("ERROR"))
        check("bad enum rejected",
              tools.run("entity_create", {"kind": "Lead", "data": {"name": "A", "stage": "nope"}}, ctx).startswith("ERROR"))
        check("wrong type rejected",
              tools.run("entity_create", {"kind": "Task", "data": {"title": "x", "done": "yes"}}, ctx).startswith("ERROR"))
        check("free-form kind still allowed",
              tools.run("entity_create", {"kind": "Scratch", "data": {"anything": 1}}, ctx).startswith("{"))
        check("schema described", "required" in tools.run("describe_entity", {"kind": "Lead"}, ctx))

        print()
        if failures:
            print(f"{len(failures)} of {checks} checks failed: {', '.join(failures)}")
            return 1
        print(f"all {checks} checks passed")
        return 0
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()


if __name__ == "__main__":
    raise SystemExit(main())
