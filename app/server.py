"""HTTP surface: chat over SSE, conversations, memory, workflows, skills."""

import asyncio
import json
import queue
import threading

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import agent, db, mcp, models, routes_extra, telegram, tools
from . import scheduler as sched
from .config import ROOT, cfg

app = FastAPI(title=f"{cfg.agent_name} (local)", docs_url="/api/docs")
app.include_router(routes_extra.router)
MCP_STATS: dict = {}
db.init_db()

STATIC = ROOT / "static"


def sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


@app.on_event("startup")
def _startup() -> None:
    global MCP_STATS
    sched.start()
    telegram.start()
    MCP_STATS = mcp.start()


@app.get("/api/health")
def health() -> dict:
    return {
        "ok": True,
        "agent": cfg.agent_name,
        "model": cfg.model,
        "base_url": cfg.base_url,
        "mock": cfg.mock,
        "stream": cfg.stream,
        "tools": len(tools.TOOLS),
        "workspace": str(cfg.workspace),
        "shell_enabled": cfg.shell_enabled,
        "scheduler_running": sched.scheduler.running,
        "telegram": bool(cfg.telegram_token),
        "require_approval": sorted(cfg.require_approval),
        "model_options": models.options(),
        "mcp": MCP_STATS,
    }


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


@app.get("/api/memories")
def memories() -> list[dict]:
    return db.list_memories()


@app.post("/api/memories")
def add_memory(payload: dict) -> dict:
    content = (payload.get("content") or "").strip()
    if not content:
        raise HTTPException(status_code=400, detail="content is required")
    return db.save_memory(content, payload.get("kind") or "fact")


@app.delete("/api/memories/{mid}")
def remove_memory(mid: str) -> dict:
    db.delete_memory(mid)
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


@app.get("/api/runs")
def runs() -> list[dict]:
    return db.list_runs()


@app.get("/api/skills")
def skills() -> list[dict]:
    return [{"name": name, "description": desc} for name, desc in tools._skill_index()]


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
