"""Extra routes: approvals and inbound hooks."""

from fastapi import APIRouter, Header, HTTPException

from . import approvals, hooks

router = APIRouter()


@router.get("/api/approvals")
def list_approvals(status: str = "pending") -> list[dict]:
    return approvals.list_approvals(status)


@router.post("/api/approvals/{aid}")
def decide_approval(aid: str, payload: dict) -> dict:
    row = approvals.decide(aid, bool(payload.get("approved")))
    if not row:
        raise HTTPException(status_code=404, detail="no such approval")
    return row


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
    if hook["secret"] and hook["secret"] != x_hook_secret:
        raise HTTPException(status_code=401, detail="bad hook secret")
    return {"reply": hooks.run(hook, payload or {})}
