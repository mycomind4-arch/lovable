"""Extra routes: approvals and inbound hooks."""

import hmac

from fastapi import APIRouter, Header, HTTPException

from . import approvals, hooks, models

router = APIRouter()


@router.get("/api/approvals")
def list_approvals(status: str = "pending") -> list[dict]:
    return approvals.list_approvals(status)


@router.post("/api/approvals/{aid}")
def decide_approval(aid: str, payload: dict) -> dict:
    if "answer" in payload:
        row = approvals.answer(aid, str(payload.get("answer") or ""))
    else:
        row = approvals.decide(aid, bool(payload.get("approved")))
    if not row:
        raise HTTPException(status_code=404, detail="no such approval")
    return row


@router.post("/api/conversations/{cid}/model")
def set_conversation_model(cid: str, payload: dict) -> dict:
    try:
        model = models.set_model(cid, (payload.get("model") or "").strip())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"conversation_id": cid, "model": model}


@router.get("/api/hooks")
def list_hooks() -> list[dict]:
    return hooks.list_hooks()


@router.post("/api/hooks")
def create_hook(payload: dict) -> dict:
    slug = (payload.get("slug") or "").strip()
    template = (payload.get("prompt_template") or "").strip()
    if not slug or not template:
        raise HTTPException(status_code=400, detail="slug and prompt_template are required")
    return hooks.create(slug, template, (payload.get("secret") or "").strip())


@router.delete("/api/hooks/{slug}")
def delete_hook(slug: str) -> dict:
    hooks.delete(slug)
    return {"deleted": slug}


@router.post("/api/hooks/{slug}")
def fire_hook(slug: str, payload: dict | None = None,
              x_hook_secret: str = Header(default="")) -> dict:
    hook = hooks.get(slug)
    if not hook:
        raise HTTPException(status_code=404, detail="no such hook")
    if hook["secret"] and not hmac.compare_digest(hook["secret"], x_hook_secret or ""):
        raise HTTPException(status_code=401, detail="bad hook secret")
    return {"reply": hooks.run(hook, payload or {})}
