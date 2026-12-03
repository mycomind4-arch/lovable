"""HTTP surface: chat over SSE, files, terminal, checkpoints, knowledge,
documents, admin, webhooks and the UI."""

import asyncio
import json
import os
import queue
import threading

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import (
    admin,
    agent,
    db,
    hooks,
    jobs,
    knowledge,
    mcp,
    memory,
    models,
    permissions,
    routes_extra,
    sandbox,
    schedules,
    security,
    snapshots,
    telegram,
    tools,
)
from . import plan as plan_store
from . import scheduler as sched
from .config import ROOT, cfg

app = FastAPI(title=f"{cfg.agent_name} (local)", docs_url="/api/docs")
app.include_router(routes_extra.router)
app.include_router(admin.router)
MCP_STATS: dict = {}
db.init_db()

STATIC = ROOT / "static"
PUBLIC_PREFIXES = ("/static", "/p/", "/api/hooks", "/api/health", "/favicon.ico")


def sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


# ------------------------------------------------------------------ middleware

@app.middleware("http")
async def guard(request: Request, call_next):
    path = request.url.path
    host = request.headers.get("host", "")
    if not security.check_host(host):
        return JSONResponse({"detail": "host not allowed"}, status_code=400)

    actor = security.actor_from(request)
    request.state.actor = actor

    is_public = path == "/" or path.startswith(PUBLIC_PREFIXES)
    if not is_public and security.auth_required() and actor is None:
        return JSONResponse({"detail": "authentication required"}, status_code=401)

    if request.method in ("POST", "PUT", "PATCH", "DELETE") and not path.startswith("/api/hooks"):
        key = (actor or {}).get("name") or (request.client.host if request.client else "unknown")
        allowed, remaining = security.limiter.allow(key)
        if not allowed:
            return JSONResponse({"detail": "rate limit exceeded"}, status_code=429,
                                headers={"Retry-After": "60"})
        if cfg.audit_enabled and path != "/api/chat":
            db.audit(f"{request.method} {path}", actor=key)

    return await call_next(request)


@app.on_event("startup")
def _startup() -> None:
    global MCP_STATS
    stored_mode = db.get_setting("mode")
    if stored_mode in ("auto", "ask", "plan"):
        cfg.mode = stored_mode
    jobs.recover()
    sched.start()
    telegram.start()
    MCP_STATS = mcp.start()
    db.audit("server.start", f"mode={cfg.mode} tools={len(tools.TOOLS)}")


# ---------------------------------------------------------------------- health

@app.get("/api/health")
def health() -> dict:
    return {
        "ok": True,
        "agent": cfg.agent_name,
        "model": cfg.model,
        "provider": cfg.provider,
        "base_url": cfg.base_url,
        "mock": cfg.mock,
        "stream": cfg.stream,
        "tools": len(tools.TOOLS),
        "workspace": str(cfg.workspace),
        "shell_enabled": cfg.shell_enabled,
        "sandbox": sandbox.status(),
        "mode": cfg.mode,
        "scheduler_running": sched.scheduler.running,
        "telegram": bool(cfg.telegram_token),
        "require_approval": sorted(cfg.require_approval),
        "gated_risks": sorted(cfg.gated_risks),
        "model_options": models.options(),
        "mcp": MCP_STATS,
        "auth": security.describe_auth(),
        "snapshots": cfg.snapshots_enabled,
    }


# --------------------------------------------------------------- conversations

@app.get("/api/conversations")
def conversations() -> list[dict]:
    rows = db.list_conversations()
    for row in rows:
        row["model"] = models.get(row["id"])
    return rows


@app.post("/api/conversations")
def new_conversation(payload: dict | None = None) -> dict:
    title = (payload or {}).get("title") or "New conversation"
    return db.create_conversation(title)


@app.delete("/api/conversations/{cid}")
def remove_conversation(cid: str) -> dict:
    db.delete_conversation(cid)
    return {"deleted": cid}


@app.get("/api/conversations/{cid}/messages")
def messages(cid: str) -> list[dict]:
    if not db.get_conversation(cid):
        raise HTTPException(status_code=404, detail="conversation not found")
    return db.list_messages(cid)


@app.get("/api/conversations/{cid}/plan")
def conversation_plan(cid: str) -> dict:
    return {"conversation_id": cid, "content": plan_store.get(cid) or ""}


@app.post("/api/chat")
async def chat(payload: dict) -> StreamingResponse:
    text = (payload.get("message") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="message is required")
    conversation_id = payload.get("conversation_id")
    if not conversation_id:
        conversation_id = db.create_conversation()["id"]

    events: queue.Queue = queue.Queue()

    def emit(kind: str, data: dict) -> None:
        events.put((kind, data))

    def work() -> None:
        try:
            agent.run_agent(conversation_id, text, emit)
        except Exception as exc:  # noqa: BLE001 - reported to the browser
            emit("error", {"message": f"{type(exc).__name__}: {exc}"})
        finally:
            events.put(None)

    threading.Thread(target=work, daemon=True).start()

    async def stream():
        yield sse("conversation", {"id": conversation_id})
        while True:
            item = await asyncio.to_thread(events.get)
            if item is None:
                break
            yield sse(item[0], item[1])
        yield sse("done", {"conversation_id": conversation_id})

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------- memory, etc.

@app.get("/api/memories")
def memories(q: str = "", kind: str = "", limit: int = 200) -> list[dict]:
    if q.strip():
        return memory.recall(q, limit=min(limit, 30), kinds=[kind] if kind else None)
    return memory.list_all(kinds=[kind] if kind else None, limit=limit)


@app.get("/api/memories/stats")
def memory_stats() -> dict:
    return memory.stats()


@app.post("/api/memories")
def add_memory(payload: dict) -> dict:
    content = (payload.get("content") or "").strip()
    if not content:
        raise HTTPException(status_code=400, detail="content is required")
    result = memory.remember(content, payload.get("kind") or "fact", payload.get("category") or "",
                             int(payload.get("importance") or 3), bool(payload.get("pinned")),
                             source="user", replaces=payload.get("replaces") or None)
    return {**result["memory"], "action": result["action"]}


@app.patch("/api/memories/{mid}")
def edit_memory(mid: str, payload: dict) -> dict:
    row = memory.update(mid, content=payload.get("content"), category=payload.get("category"),
                        importance=payload.get("importance"), pinned=payload.get("pinned"))
    if not row:
        raise HTTPException(status_code=404, detail="no such memory")
    return row


@app.delete("/api/memories/{mid}")
def remove_memory(mid: str) -> dict:
    if not memory.forget(mid):
        raise HTTPException(status_code=404, detail="no such memory")
    return {"deleted": mid}


@app.get("/api/workflows")
def workflows() -> list[dict]:
    return db.list_workflows()


@app.post("/api/workflows")
def add_workflow(payload: dict) -> dict:
    name = (payload.get("name") or "").strip()
    cron = (payload.get("cron") or "").strip()
    prompt = (payload.get("prompt") or "").strip()
    if not (name and cron and prompt):
        raise HTTPException(status_code=400, detail="name, cron and prompt are required")
    try:
        sched.parse_cron(cron)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    row = db.create_workflow(name, cron, prompt)
    sched.reload_jobs()
    return row


@app.delete("/api/workflows/{wid}")
def remove_workflow(wid: str) -> dict:
    db.delete_workflow(wid)
    sched.reload_jobs()
    return {"deleted": wid}


@app.get("/api/jobs")
def jobs_list(status: str = "") -> dict:
    return {"jobs": jobs.list_jobs(status or None), "stats": jobs.stats()}


@app.post("/api/jobs")
def jobs_start(payload: dict) -> dict:
    try:
        return jobs.start(payload.get("goal") or "", payload.get("conversation_id"), payload.get("max_steps"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/jobs/{jid}")
def jobs_get(jid: str) -> dict:
    job = jobs.get(jid)
    if not job:
        raise HTTPException(status_code=404, detail="no such job")
    return {**job, "recent": jobs.transcript(jid)}


@app.post("/api/jobs/{jid}/cancel")
def jobs_cancel(jid: str) -> dict:
    try:
        return jobs.cancel(jid)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="no such job") from exc


@app.get("/api/inbox")
def inbox_list(unread: bool = False) -> list[dict]:
    return jobs.inbox(unread_only=unread)


@app.post("/api/inbox/read")
def inbox_read(payload: dict | None = None) -> dict:
    return {"marked": jobs.mark_read((payload or {}).get("id"))}


@app.get("/api/permissions")
def permission_rules() -> dict:
    return {"rules": permissions.list_rules(), "summary": permissions.summary(),
            "presets": sorted(permissions.PRESETS)}


@app.post("/api/permissions")
def add_permission(payload: dict) -> dict:
    try:
        return permissions.add_rule(
            payload.get("tool") or "", payload.get("action") or "", payload.get("match") or "",
            payload.get("scope") or "global", int(payload.get("priority") or 0), payload.get("note") or "")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/permissions/{rid}")
def remove_permission_rule(rid: str) -> dict:
    if not permissions.remove_rule(rid):
        raise HTTPException(status_code=404, detail="no such rule")
    return {"deleted": rid}


@app.post("/api/permissions/preset/{name}")
def apply_permission_preset(name: str) -> dict:
    try:
        return {"added": permissions.apply_preset(name)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/permissions/check")
def check_permission_route(payload: dict) -> dict:
    return permissions.explain(payload.get("tool") or "", payload.get("args") or {},
                               interactive=not payload.get("unattended"))


@app.get("/api/schedules")
def schedules_list() -> dict:
    return {"tasks": schedules.list_all(), "stats": schedules.stats()}


@app.post("/api/schedules")
def schedules_create(payload: dict) -> dict:
    try:
        return schedules.create(
            payload.get("name") or "", payload.get("prompt") or "", payload.get("kind") or "cron",
            payload.get("cron") or "", payload.get("interval_minutes"), payload.get("run_at") or "",
            payload.get("timezone") or "UTC", int(payload.get("max_retries") or 0),
            int(payload.get("retry_delay_minutes") or 5), bool(payload.get("notify_on_success")),
            payload.get("max_steps"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.patch("/api/schedules/{sid}")
def schedules_update(sid: str, payload: dict) -> dict:
    try:
        return schedules.update(sid, **payload)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="no such task") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/schedules/{sid}/{action}")
def schedules_action(sid: str, action: str) -> dict:
    try:
        if action == "pause":
            return schedules.pause(sid)
        if action == "resume":
            return schedules.resume(sid)
        if action == "run":
            return schedules.run_now(sid)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="no such task") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    raise HTTPException(status_code=400, detail="action must be pause, resume or run")


@app.get("/api/schedules/{sid}/history")
def schedules_history(sid: str, limit: int = 20) -> list[dict]:
    try:
        return schedules.history(sid, min(limit, 100))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="no such task") from exc


@app.delete("/api/schedules/{sid}")
def schedules_delete(sid: str) -> dict:
    if not schedules.delete(sid):
        raise HTTPException(status_code=404, detail="no such task")
    return {"deleted": sid}


@app.get("/api/runs")
def runs() -> list[dict]:
    return db.list_runs()


@app.get("/api/skills")
def skills() -> list[dict]:
    return [{"name": name, "description": desc} for name, desc in tools._skill_index()]


@app.get("/api/tools")
def tool_list() -> list[dict]:
    return tools.catalogue()


# --------------------------------------------------------------------- files

@app.get("/api/files")
def file_tree(path: str = ".") -> dict:
    root = tools._safe_path(path)
    if not root.is_dir():
        raise HTTPException(status_code=404, detail="not a directory")
    entries = []
    for name in sorted(os.listdir(root))[:500]:
        full = root / name
        if name in {".git", "node_modules", "__pycache__", ".venv"}:
            continue
        try:
            stat = full.stat()
        except OSError:
            continue
        entries.append({
            "name": name,
            "path": str(full.relative_to(cfg.workspace)),
            "dir": full.is_dir(),
            "size": 0 if full.is_dir() else stat.st_size,
            "modified": int(stat.st_mtime),
        })
    return {"path": path, "entries": entries}


@app.get("/api/files/content")
def file_content(path: str) -> dict:
    target = tools._safe_path(path)
    if not target.is_file():
        raise HTTPException(status_code=404, detail="no such file")
    if target.stat().st_size > 2_000_000:
        raise HTTPException(status_code=413, detail="file is too large to open here")
    try:
        text = target.read_text()
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=415, detail="file is not text") from exc
    return {"path": path, "content": text, "size": target.stat().st_size}


@app.put("/api/files/content")
def save_file(payload: dict) -> dict:
    path = (payload.get("path") or "").strip()
    if not path:
        raise HTTPException(status_code=400, detail="path is required")
    target = tools._safe_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(payload.get("content") or "")
    db.audit("file.write", path)
    return {"saved": path, "size": target.stat().st_size}


@app.post("/api/terminal")
def terminal(payload: dict) -> dict:
    command = (payload.get("command") or "").strip()
    if not command:
        raise HTTPException(status_code=400, detail="command is required")
    if not cfg.shell_enabled:
        raise HTTPException(status_code=403, detail="shell is disabled")
    proc, confined, error = sandbox.run(command, str(cfg.workspace),
                                        int(payload.get("timeout") or cfg.shell_timeout))
    if proc is None:
        return {"exit": -1, "output": error, "confined": confined}
    db.audit("terminal.run", command[:400])
    output = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
    return {"exit": proc.returncode, "output": output[-20000:], "confined": confined}


@app.post("/api/upload")
async def upload(request: Request) -> dict:
    form = await request.form()
    upload_file = form.get("file")
    if upload_file is None:
        raise HTTPException(status_code=400, detail="file is required")
    name = os.path.basename(getattr(upload_file, "filename", "") or "upload.bin")
    target = tools._safe_path(f"uploads/{name}")
    target.parent.mkdir(parents=True, exist_ok=True)
    data = await upload_file.read()
    target.write_bytes(data)
    db.audit("file.upload", f"{name} ({len(data)} bytes)")
    return {"path": str(target.relative_to(cfg.workspace)), "bytes": len(data)}


# ---------------------------------------------------------------- checkpoints

@app.get("/api/snapshots")
def list_snapshots(conversation_id: str | None = None) -> list[dict]:
    return snapshots.list_snapshots(limit=50, conversation_id=conversation_id)


@app.post("/api/snapshots")
def make_snapshot(payload: dict | None = None) -> dict:
    payload = payload or {}
    try:
        return snapshots.create(payload.get("label") or "manual checkpoint",
                                payload.get("conversation_id"))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/snapshots/{sid}/restore")
def restore_snapshot(sid: str) -> dict:
    try:
        row = snapshots.restore(sid)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"restored": row["id"], "label": row["label"]}


@app.get("/api/snapshots/{sid}/diff")
def snapshot_diff(sid: str) -> dict:
    try:
        return snapshots.diff(sid)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=404, detail=str(exc)) from exc


# ------------------------------------------------------------------ knowledge

@app.get("/api/kb")
def kb_documents() -> dict:
    return {"documents": knowledge.documents(), "stats": knowledge.stats()}


@app.post("/api/kb")
def kb_add(payload: dict) -> dict:
    title = (payload.get("title") or "").strip()
    text = payload.get("text") or ""
    path = (payload.get("path") or "").strip()
    if path:
        result = knowledge.add_file(tools._safe_path(path), title or None)
    elif text:
        result = knowledge.add(title or "untitled", text, payload.get("source") or "manual")
    else:
        raise HTTPException(status_code=400, detail="text or path is required")
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@app.get("/api/kb/search")
def kb_search(q: str, limit: int = 5) -> dict:
    return {"query": q, "results": knowledge.search(q, limit)}


@app.delete("/api/kb/{doc_id}")
def kb_delete(doc_id: str) -> dict:
    knowledge.remove(doc_id)
    return {"deleted": doc_id}


# ------------------------------------------------------------------ published

@app.get("/p/{slug}/{filename:path}")
def published(slug: str, filename: str = "") -> FileResponse:
    base = (cfg.public_dir / slug).resolve()
    if cfg.public_dir not in base.parents:
        raise HTTPException(status_code=404, detail="not found")
    target = (base / (filename or "index.html")).resolve()
    if target != base and base not in target.parents:
        raise HTTPException(status_code=404, detail="not found")
    if target.is_dir():
        target = target / "index.html"
    if not target.is_file():
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(target)


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC / "index.html")


app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")


__all__ = ["app", "hooks"]
