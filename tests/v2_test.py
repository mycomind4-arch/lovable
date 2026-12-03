"""v2 regression suite: the defect fixes plus the capability layer.

    python tests/v2_test.py

Covers message-window ordering, risk gating, plan mode, unattended runs,
path handling, cascade deletes, checkpoints, knowledge, documents, auth,
slash commands, the admin API and the app builder.
"""

import os
import pathlib
import sys
import tempfile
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


def main() -> int:
    workdir = pathlib.Path(tempfile.mkdtemp(prefix="v2-test-"))
    os.environ.update({
        "MOCK_LLM": "1",
        "WORKSPACE": str(workdir / "workspace"),
        "DATA_DIR": str(workdir / "data"),
        "PUBLIC_DIR": str(workdir / "public"),
        "MCP_CONFIG": str(workdir / "no-mcp.json"),
        "APPROVAL_TIMEOUT": "2",
        "RATE_LIMIT_PER_MIN": "0",
    })
    sys.path.insert(0, str(ROOT))

    from app import (
        agent,
        appbuilder,
        approvals,
        db,
        documents,
        knowledge,
        llm,
        models,
        pricing,
        sandbox,
        security,
        slash,
        snapshots,
        tools,
    )
    from app.config import cfg

    db.init_db()

    # ---------------------------------------------------------- registry
    print("registry")
    names = [entry["name"] for entry in tools.catalogue()]
    check("no duplicate tool names", len(names) == len(set(names)), str(len(names)))
    check("catalogue is large", len(names) >= 65, str(len(names)))
    check("every tool declares a risk",
          all(entry["risk"] in ("low", "medium", "high") for entry in tools.catalogue()))
    for name in ("run_shell", "bash", "python", "entity_delete", "git_publish"):
        check(f"{name} is high risk", tools.risk_of(name) == "high", tools.risk_of(name))
    check("read_file is low risk", tools.risk_of("read_file") == "low")

    # ------------------------------------------------------------- gating
    print("gating")
    cfg.gated_risks = {"high"}
    check("bash needs approval by risk", approvals.needs_approval("bash"))
    check("python needs approval by risk", approvals.needs_approval("python"))
    check("read_file needs no approval", not approvals.needs_approval("read_file"))
    cfg.approval_allow = {"bash"}
    check("allow list overrides gating", not approvals.needs_approval("bash"))
    cfg.approval_allow = set()

    cfg.mode = "plan"
    check("plan mode blocks writes", approvals.blocked_by_plan("write_file"))
    check("plan mode blocks shell", approvals.blocked_by_plan("run_shell"))
    check("plan mode allows reads", not approvals.blocked_by_plan("read_file"))
    cfg.mode = "auto"
    check("auto mode blocks nothing", not approvals.blocked_by_plan("run_shell"))
    cfg.mode = "ask"

    env_example = (ROOT / ".env.example").read_text()
    check(".env.example gates bash", "REQUIRE_APPROVAL=run_shell,bash,entity_delete" in env_example,
          env_example.split("REQUIRE_APPROVAL=")[-1][:60])
    check(".env.example documents GATED_RISKS", "GATED_RISKS=high" in env_example)

    # ------------------------------------------------------------ history
    print("history window")
    conversation = db.create_conversation("long")
    for index in range(70):
        db.add_message(conversation["id"], "user", content=f"old message {index}")
    window = db.list_messages(conversation["id"], cfg.max_history)
    check("window keeps the newest messages", window[-1]["content"] == "old message 69", window[-1]["content"])
    check("window size honoured", len(window) == cfg.max_history, str(len(window)))
    check("window is in ascending order",
          [row["content"] for row in window] == sorted(row["content"] for row in window))
    check("history includes the latest turn",
          any(message["content"] == "old message 69" for message in agent.history(conversation["id"])))

    long_run = agent.run_agent(conversation["id"], "what time is it", interactive=False)
    check("long conversation still answers", "Stopped after" not in long_run, long_run[:160])
    check("long conversation ran the tool", "current_time" in long_run or "Mock model" in long_run, long_run[:160])

    # ------------------------------------------------------- unattended runs
    print("unattended runs")
    workflow = db.create_workflow("nightly", "0 3 * * *", "please run a shell command")
    from app import scheduler
    started = time.time()
    scheduler._fire(workflow)
    elapsed = time.time() - started
    check("scheduled run does not wait for a human", elapsed < 10, f"{elapsed:.1f}s")
    rows = approvals.list_approvals(None)
    check("scheduled run is refused, not queued",
          all(row["status"] != "pending" for row in rows), str(rows))
    run = db.list_runs(1)[0]
    check("scheduled run recorded", run["status"] == "success", run["status"])

    # ------------------------------------------------------------- paths
    print("path handling")
    check("skill traversal refused",
          tools.run("use_skill", {"name": "../../README"}, {}).startswith("ERROR"))
    check("workspace escape refused",
          tools.run("read_file", {"path": "../outside.txt"}, {}).startswith("ERROR"))
    check("shell status is honest", isinstance(sandbox.status()["confined"], bool))

    # -------------------------------------------------------- cascade delete
    print("cascade delete")
    victim = db.create_conversation("doomed")
    db.add_message(victim["id"], "user", content="hello")
    from app import plan as plan_store
    plan_store.set_plan(victim["id"], ["one", "two"])
    models.set_model(victim["id"], models.options()[0])
    db.add_snapshot("snap-1", victim["id"], "before", 1, 10)
    db.delete_conversation(victim["id"])
    check("messages gone", db.count_messages(victim["id"]) == 0)
    check("plan gone", plan_store.get(victim["id"]) is None)
    check("model choice gone", db.query_one(
        "SELECT * FROM conversation_models WHERE conversation_id = ?", (victim["id"],)) is None)
    check("snapshot row gone", db.query_one(
        "SELECT * FROM snapshots WHERE conversation_id = ?", (victim["id"],)) is None)

    # ---------------------------------------------------------- checkpoints
    print("checkpoints")
    tools.run("write_file", {"path": "keep.txt", "content": "original"}, {})
    first = snapshots.create("before edit", "conv-x")
    tools.run("write_file", {"path": "keep.txt", "content": "changed"}, {})
    tools.run("write_file", {"path": "extra.txt", "content": "new file"}, {})
    difference = snapshots.diff(first["id"])
    check("diff sees the added file", "extra.txt" in difference["added"], str(difference["added"]))
    snapshots.restore(first["id"])
    restored = (cfg.workspace / "keep.txt").read_text()
    check("restore brings the old content back", restored == "original", restored)
    check("restore removes later files", not (cfg.workspace / "extra.txt").exists())
    check("snapshots listed", any(row["id"] == first["id"] for row in snapshots.list_snapshots()))

    # ------------------------------------------------------------ knowledge
    print("knowledge base")
    knowledge.add("Deployment notes", "The staging deploy runs on Fridays. Rollback is one command. "
                                     "Never deploy on a Friday afternoon without a second reviewer.", "test")
    hits = knowledge.search("rollback command")
    check("bm25 finds the passage", bool(hits) and "Rollback" in hits[0]["text"], str(hits[:1]))
    check("unrelated query finds nothing", knowledge.search("zebra xylophone") == [])
    check("stats count the document", knowledge.stats()["documents"] >= 1, str(knowledge.stats()))

    # ------------------------------------------------------------ documents
    print("documents")
    markdown = "# Summary\n\n## Numbers\n\n- revenue up\n- churn down\n\nClosing paragraph."
    docx_out = documents.create(str(cfg.workspace / "out.docx"), "Q3", markdown)
    check("docx written", (cfg.workspace / "out.docx").is_file(), docx_out)
    pptx_out = documents.create(str(cfg.workspace / "out.pptx"), "Q3", markdown)
    check("pptx written", (cfg.workspace / "out.pptx").is_file(), pptx_out)
    xlsx_out = documents.create(str(cfg.workspace / "out.xlsx"), "Sheet",
                                data=[{"name": "a", "value": 1}, {"name": "b", "value": 2}])
    check("xlsx written", (cfg.workspace / "out.xlsx").is_file(), xlsx_out)
    pdf_out = documents.create(str(cfg.workspace / "out.pdf"), "Q3", markdown)
    check("pdf written", (cfg.workspace / "out.pdf").is_file(), pdf_out)
    html_out = documents.create(str(cfg.workspace / "out.html"), "Q3", markdown)
    check("html written", (cfg.workspace / "out.html").is_file(), html_out)
    check("unknown extension refused",
          documents.create(str(cfg.workspace / "out.zzz"), "x", "y").startswith("ERROR"))

    # -------------------------------------------------------------- pricing
    print("accounting")
    cost = pricing.cost("gpt-4o-mini", 1000, 1000)
    check("cost is computed", cost > 0, str(cost))
    check("unknown model costs zero", pricing.cost("mystery-model", 1000, 1000) == 0)
    db.add_usage("conv-x", "gpt-4o-mini", "openai", 100, 50, cost)
    summary = db.usage_summary()
    check("usage recorded", summary["calls"] >= 1 and summary["prompt_tokens"] >= 100, str(summary))

    # ------------------------------------------------------------- security
    print("security")
    made = security.create_key("test key", "admin")
    check("key is returned once", made["key"].startswith("sk-local-"), made["key"][:12])
    check("key verifies", (security.verify(made["key"]) or {}).get("role") == "admin")
    check("wrong key rejected", security.verify("sk-local-nope") is None)
    check("role ordering", security.role_at_least("owner", "admin") and not security.role_at_least("viewer", "admin"))
    check("host check allows localhost", security.check_host("127.0.0.1:8000"))
    check("host check rejects strangers", not security.check_host("evil.example.com"))
    db.revoke_api_key(made["id"])
    check("revoked key rejected", security.verify(made["key"]) is None)

    # -------------------------------------------------------- slash commands
    print("slash commands")
    handled, reply = slash.handle("/help", "conv-x")
    check("/help handled", handled and "/tools" in reply)
    handled, reply = slash.handle("/tools", "conv-x")
    check("/tools lists tools", handled and "run_shell" in reply)
    handled, reply = slash.handle("/cost", "conv-x")
    check("/cost reports spend", handled and "$" in reply, reply[:80])
    handled, reply = slash.handle("/mode plan", "conv-x")
    check("/mode switches", handled and cfg.mode == "plan", reply)
    slash.handle("/mode ask", "conv-x")
    handled, reply = slash.handle("/snapshot v2 checkpoint", "conv-x")
    check("/snapshot saves", handled and "checkpoint" in reply, reply[:80])
    handled, reply = slash.handle("/init", "conv-x")
    check("/init writes AGENTS.md", handled and (cfg.workspace / cfg.agents_file).is_file(), reply[:80])
    check("normal text is not a command", slash.handle("hello", "conv-x") == (False, ""))

    # -------------------------------------------------------------- builder
    print("app builder")
    scaffold = appbuilder.scaffold("demo-site", "static", "Demo")
    check("static scaffold", (cfg.workspace / "demo-site" / "index.html").is_file(), scaffold[:120])
    check("scaffold refuses to overwrite",
          appbuilder.scaffold("demo-site", "static").startswith("ERROR"))
    appbuilder.scaffold("demo-react", "vite-react", "Demo React")
    check("react scaffold has package.json", (cfg.workspace / "demo-react" / "package.json").is_file())
    check("react scaffold has an app", (cfg.workspace / "demo-react" / "src" / "App.jsx").is_file())
    preview = appbuilder.preview("demo-site", "demo-site", build_first=False)
    check("preview publishes", (cfg.public_dir / "demo-site" / "index.html").is_file(), preview[:120])
    check("unknown template refused", appbuilder.scaffold("x", "cobol").startswith("ERROR"))
    # Force "no token" explicitly. Without this the test used whatever GITHUB_TOKEN
    # the developer had exported and created a real repository on their account.
    saved_token, cfg.github_token = cfg.github_token, ""
    try:
        check("git publish needs a token", appbuilder.git_publish("demo-site", "demo").startswith("ERROR"))
    finally:
        cfg.github_token = saved_token

    # ------------------------------------------------------------ http api
    print("http surface")
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        print("  skip: httpx is not installed, cannot drive the API in-process")
        TestClient = None
    if TestClient:
        from app.server import app as fastapi_app
        with TestClient(fastapi_app) as client:
            health = client.get("/api/health").json()
            check("health ok", health["ok"] is True)
            check("health reports gating", "gated_risks" in health and "sandbox" in health)
            check("tools endpoint", len(client.get("/api/tools").json()) >= 65)
            check("ui served", "Superagent" in client.get("/").text)
            check("static js served", "handleEvent" in client.get("/static/app.js").text)
            files = client.get("/api/files").json()
            check("file tree lists entries", any(entry["name"] == "keep.txt" for entry in files["entries"]),
                  str([entry["name"] for entry in files["entries"]][:5]))
            content = client.get("/api/files/content?path=keep.txt").json()
            check("file content reads", content["content"] == "original", content["content"][:40])
            saved = client.put("/api/files/content", json={"path": "keep.txt", "content": "edited"}).json()
            check("file content writes", saved["size"] == 6)
            term = client.post("/api/terminal", json={"command": "echo from-terminal"}).json()
            check("terminal runs", "from-terminal" in term["output"], str(term)[:120])
            check("terminal refuses traversal-free cwd? n/a", term["exit"] == 0)
            snaps = client.get("/api/snapshots").json()
            check("snapshots endpoint", isinstance(snaps, list) and snaps)
            made_snap = client.post("/api/snapshots", json={"label": "api checkpoint"}).json()
            check("snapshot created over http", made_snap["files"] >= 0, str(made_snap)[:120])
            kb = client.post("/api/kb", json={"title": "api doc", "text": "the api can index text"}).json()
            check("kb add over http", "id" in kb, str(kb)[:120])
            found = client.get("/api/kb/search?q=index").json()
            check("kb search over http", bool(found["results"]), str(found)[:120])
            admin_overview = client.get("/api/admin/overview").json()
            check("admin overview", admin_overview["tools"] >= 65, str(admin_overview)[:120])
            check("admin audit", isinstance(client.get("/api/admin/audit").json(), list))
            check("admin metrics", "model_calls_total" in client.get("/api/admin/metrics").json())
            key_row = client.post("/api/admin/keys", json={"name": "ci", "role": "viewer"}).json()
            check("admin can mint a key", key_row["key"].startswith("sk-local-"))
            check("minting a key does not lock the session out",
                  client.get("/api/memories").status_code == 200)
            check("admin settings change",
                  client.post("/api/admin/settings", json={"max_steps": 30}).json()["changed"]["max_steps"] == 30)
            check("admin rejects bad settings",
                  client.post("/api/admin/settings", json={"mode": "nope"}).status_code == 400)
            backup = client.post("/api/admin/backup").json()
            check("backup produced", backup["bytes"] > 0, str(backup)[:120])
            plan = client.get("/api/conversations").json()
            check("conversations listed", isinstance(plan, list))

            # auth enforcement
            cfg.api_token = "secret-token"
            cfg.auth_required = True
            security.limiter.limit = 0
            check("unauthenticated read is refused",
                  client.get("/api/memories").status_code == 401)
            check("authenticated read is allowed",
                  client.get("/api/memories", headers={"X-API-Key": "secret-token"}).status_code == 200)
            check("wrong token refused",
                  client.get("/api/memories", headers={"X-API-Key": "nope"}).status_code == 401)
            cfg.api_token = ""
            cfg.auth_required = False

    # ---------------------------------------------------------------- llm
    print("model layer")
    check("provider detection: claude", llm.provider_for("claude-3-5-sonnet") == "anthropic")
    check("provider detection: gemini", llm.provider_for("gemini-1.5-pro") == "gemini")
    check("provider detection: openai", llm.provider_for("gpt-4o-mini") == "openai")
    text, calls, usage = llm.complete([{"role": "user", "content": "hello"}], [])
    check("mock completion returns a tool call", bool(calls) and isinstance(usage, dict), str(calls)[:80])
    text, calls, usage = llm.complete([{"role": "tool", "content": "done", "name": "x"}], [])
    check("mock completion returns text after a tool", "Mock model" in text, text[:60])

    # Gemini 3 refuses a tool loop unless the thought signature is echoed back.
    _, gemini_contents = llm._gemini_convert([
        {"role": "user", "content": "write it"},
        {"role": "assistant", "content": "", "tool_calls": [{
            "id": "call_1", "type": "function",
            "function": {"name": "write_file", "arguments": '{"path": "a.txt"}'},
            "thought_signature": "sig-abc",
        }]},
        {"role": "tool", "content": "Wrote 1 char", "name": "write_file"},
    ])
    model_parts = gemini_contents[1]["parts"]
    check("gemini keeps the thought signature",
          model_parts[0].get("thoughtSignature") == "sig-abc", str(model_parts)[:160])
    check("gemini sends the call itself",
          model_parts[0]["functionCall"]["name"] == "write_file", str(model_parts)[:120])
    check("gemini sends the tool result back",
          gemini_contents[2]["parts"][0]["functionResponse"]["name"] == "write_file")

    print()
    if failures:
        print(f"{len(failures)} of {checks} checks failed: {', '.join(failures)}")
        return 1
    print(f"all {checks} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
