"""Admin surface: overview, audit, usage, keys, settings, backup, metrics."""

import json
import os
import shutil
import sqlite3
import time
import zipfile
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

from . import db, knowledge, sandbox, security, tools
from .config import cfg

router = APIRouter(prefix="/api/admin", tags=["admin"])
STARTED = time.time()


def require_admin(request: Request) -> dict:
    actor = getattr(request.state, "actor", None)
    if actor is None:
        return {"name": "local", "role": "owner"}
    if not security.role_at_least(actor.get("role", "viewer"), "admin"):
        raise HTTPException(status_code=403, detail="admin role required")
    return actor


@router.get("/overview")
def overview(request: Request) -> dict:
    require_admin(request)
    usage = db.usage_summary()
    conversations = db.list_conversations()
    total, used, free = shutil.disk_usage(str(cfg.workspace))
    return {
        "agent": cfg.agent_name,
        "mode": cfg.mode,
        "model": cfg.model,
        "provider": cfg.provider,
        "uptime_seconds": int(time.time() - STARTED),
        "tools": len(tools.TOOLS),
        "by_risk": {level: len([t for t in tools.catalogue() if t["risk"] == level])
                    for level in ("low", "medium", "high")},
        "conversations": len(conversations),
        "messages": sum(c.get("message_count") or 0 for c in conversations),
        "memories": len(db.list_memories(1000)),
        "knowledge": knowledge.stats(),
        "snapshots": len(db.list_snapshots(limit=1000)),
        "workflows": len(db.list_workflows()),
        "usage": usage,
        "disk": {"free": free, "total": total, "used": used},
        "database_bytes": cfg.db_path.stat().st_size if cfg.db_path.exists() else 0,
        "sandbox": sandbox.status(),
        "auth": security.describe_auth(),
    }


@router.get("/audit")
def audit(request: Request, limit: int = 100) -> list[dict]:
    require_admin(request)
    return db.list_audit(max(1, min(limit, 500)))


@router.get("/usage")
def usage(request: Request, limit: int = 100) -> dict:
    require_admin(request)
    return {"summary": db.usage_summary(), "recent": db.list_usage(max(1, min(limit, 500)))}


@router.get("/keys")
def keys(request: Request) -> list[dict]:
    require_admin(request)
    return db.list_api_keys()


@router.post("/keys")
def make_key(request: Request, payload: dict) -> dict:
    actor = require_admin(request)
    name = (payload.get("name") or "").strip() or "key"
    role = (payload.get("role") or "admin").strip().lower()
    if role not in security.ROLES:
        raise HTTPException(status_code=400, detail=f"role must be one of {list(security.ROLES)}")
    row = security.create_key(name, role)
    db.audit("admin.key.create", f"{name} role={role}", actor=actor.get("name", "local"))
    return row  # includes the raw key exactly once


@router.delete("/keys/{kid}")
def drop_key(kid: str, request: Request) -> dict:
    actor = require_admin(request)
    db.revoke_api_key(kid)
    db.audit("admin.key.revoke", kid, actor=actor.get("name", "local"))
    return {"revoked": kid}


@router.get("/settings")
def get_settings(request: Request) -> dict:
    require_admin(request)
    return {
        "runtime": {
            "mode": cfg.mode,
            "model": cfg.model,
            "provider": cfg.provider,
            "temperature": cfg.temperature,
            "max_steps": cfg.max_steps,
            "max_history": cfg.max_history,
            "shell_enabled": cfg.shell_enabled,
            "require_approval": sorted(cfg.require_approval),
            "gated_risks": sorted(cfg.gated_risks),
            "approval_allow": sorted(cfg.approval_allow),
            "snapshots_enabled": cfg.snapshots_enabled,
            "auth_required": security.auth_required(),
        },
        "stored": db.all_settings(),
    }


@router.post("/settings")
def set_setting(request: Request, payload: dict) -> dict:
    """Only the settings that are safe to change at runtime."""
    actor = require_admin(request)
    changed = {}
    if "mode" in payload:
        mode = str(payload["mode"]).lower()
        if mode not in ("auto", "ask", "plan"):
            raise HTTPException(status_code=400, detail="mode must be auto, ask or plan")
        cfg.mode = mode
        db.set_setting("mode", mode)
        changed["mode"] = mode
    if "temperature" in payload:
        try:
            value = max(0.0, min(float(payload["temperature"]), 2.0))
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="temperature must be a number") from exc
        cfg.temperature = value
        db.set_setting("temperature", value)
        changed["temperature"] = value
    if "max_steps" in payload:
        try:
            value = max(1, min(int(payload["max_steps"]), 200))
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="max_steps must be an integer") from exc
        cfg.max_steps = value
        db.set_setting("max_steps", value)
        changed["max_steps"] = value
    if "gated_risks" in payload:
        risks = [str(item).lower() for item in payload["gated_risks"]]
        if any(risk not in ("low", "medium", "high") for risk in risks):
            raise HTTPException(status_code=400, detail="gated_risks must be low, medium or high")
        cfg.gated_risks = set(risks)
        db.set_setting("gated_risks", risks)
        changed["gated_risks"] = risks
    if not changed:
        raise HTTPException(status_code=400, detail="nothing to change")
    db.audit("admin.settings", json.dumps(changed), actor=actor.get("name", "local"))
    return {"changed": changed}


@router.post("/backup")
def backup(request: Request) -> dict:
    require_admin(request)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    target = cfg.data_dir / f"backup-{stamp}.zip"
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        if cfg.db_path.exists():
            archive.write(cfg.db_path, "agent.db")
        for name in ("snapshots",):
            folder = cfg.data_dir / name
            for path in folder.glob("*") if folder.is_dir() else []:
                archive.write(path, f"{name}/{path.name}")
        for path in cfg.workspace.rglob("*"):
            if path.is_file() and ".git" not in path.parts and "node_modules" not in path.parts:
                archive.write(path, f"workspace/{path.relative_to(cfg.workspace)}")
    db.audit("admin.backup", target.name)
    return {"file": target.name, "bytes": target.stat().st_size,
            "download": f"/api/admin/backup/{target.name}"}


@router.get("/backup/{name}")
def download_backup(name: str, request: Request) -> FileResponse:
    require_admin(request)
    safe = os.path.basename(name)
    path = cfg.data_dir / safe
    if not safe.startswith("backup-") or not path.is_file():
        raise HTTPException(status_code=404, detail="no such backup")
    return FileResponse(path, filename=safe)


@router.post("/vacuum")
def vacuum(request: Request) -> dict:
    require_admin(request)
    before = cfg.db_path.stat().st_size if cfg.db_path.exists() else 0
    db.execute("VACUUM")
    after = cfg.db_path.stat().st_size if cfg.db_path.exists() else 0
    db.audit("admin.vacuum", f"{before} -> {after}")
    return {"before": before, "after": after}


@router.get("/metrics")
def metrics(request: Request) -> dict:
    require_admin(request)
    usage = db.usage_summary()
    conversations = db.list_conversations()
    return {
        "uptime_seconds": int(time.time() - STARTED),
        "tools_total": len(tools.TOOLS),
        "conversations_total": len(conversations),
        "messages_total": sum(c.get("message_count") or 0 for c in conversations),
        "memories_total": len(db.list_memories(1000)),
        "model_calls_total": usage["calls"],
        "tokens_prompt_total": usage["prompt_tokens"],
        "tokens_completion_total": usage["completion_tokens"],
        "cost_total": usage["cost"],
        "cost_today": usage["today_cost"],
        "snapshots_total": len(db.list_snapshots(limit=1000)),
        "workflows_total": len(db.list_workflows()),
    }


@router.post("/reset-conversation/{cid}")
def reset_conversation(cid: str, request: Request) -> dict:
    require_admin(request)
    db.delete_conversation(cid)
    db.audit("admin.conversation.delete", cid)
    return {"deleted": cid}


__all__ = ["router", "require_admin", "Path", "sqlite3"]
