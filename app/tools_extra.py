"""Agent-surface tools: a persistent Python runner, a task plan, user messaging,
static publishing and image generation.

File editing lives in tools_kimi.py so each tool name is registered exactly once.
"""

import json
import shutil

import requests

from . import plan as plan_store
from . import sessions
from .config import cfg
from .tools import _safe_path, tool

# -------------------------------------------------------------------- python

@tool("python",
      "Run Python in a persistent session: variables and imports survive between calls. "
      "Use print() to see values. The working directory is the workspace.",
      {"code": {"type": "string"}}, ["code"], risk="high", category="machine")
def python(code: str, ctx=None) -> str:
    try:
        return sessions.run(code)
    except TimeoutError as exc:
        sessions.reset()
        return f"ERROR: {exc} (session restarted, variables were lost)"
    except Exception as exc:  # noqa: BLE001
        sessions.reset()
        return f"ERROR: python session failed: {exc}"


# ---------------------------------------------------------------------- plan

@tool("update_plan",
      "Record the task plan as a numbered checklist. Send the full list each time; "
      "mark finished steps with a leading '[x]'.",
      {"steps": {"type": "array", "items": {"type": "string"}}}, ["steps"],
      risk="low", category="plan")
def update_plan(steps: list, ctx=None) -> str:
    conversation_id = (ctx or {}).get("conversation_id")
    if not conversation_id:
        return "ERROR: a plan needs a conversation to live in"
    content = plan_store.set_plan(conversation_id, steps or [])
    emit = (ctx or {}).get("emit")
    if emit:
        emit("plan", {"steps": steps or [], "content": content})
    return f"plan saved:\n{content}"


@tool("read_plan", "Show the current task plan for this conversation.", {},
      risk="low", category="plan")
def read_plan(ctx=None) -> str:
    content = plan_store.get((ctx or {}).get("conversation_id"))
    return content or "no plan yet"


# ------------------------------------------------------------------ messaging

@tool("notify_user",
      "Send the user a short progress note without waiting for a reply. "
      "Use it when you change approach or finish a big step.",
      {"message": {"type": "string"}}, ["message"], risk="low", category="messaging")
def notify_user(message: str, ctx=None) -> str:
    emit = (ctx or {}).get("emit")
    if emit:
        emit("notice", {"message": str(message)[:600]})
    return "noted"


@tool("ask_user",
      "Ask the user a question and wait for their typed answer. Use only when you are genuinely "
      "blocked on a decision you cannot make yourself.",
      {"question": {"type": "string"}}, ["question"], risk="low", category="messaging")
def ask_user(question: str, ctx=None) -> str:
    from . import approvals

    ctx = ctx or {}
    return approvals.ask(
        str(question),
        ctx.get("conversation_id"),
        ctx.get("emit") or (lambda kind, data: None),
        ctx.get("interactive", True),
    )


# ------------------------------------------------------------------- publish

@tool("publish_site",
      "Publish a directory from the workspace as a static site served at /p/<slug>/.",
      {"path": {"type": "string", "description": "Directory to publish."},
       "slug": {"type": "string", "description": "URL name, e.g. report."}},
      ["path", "slug"], risk="medium", category="publish")
def publish_site(path: str, slug: str, ctx=None) -> str:
    source = _safe_path(path)
    if not source.is_dir():
        return f"ERROR: not a directory: {path}"
    clean = "".join(ch for ch in slug.lower() if ch.isalnum() or ch in "-_") or "site"
    destination = cfg.public_dir / clean
    if destination.exists():
        shutil.rmtree(destination)
    shutil.copytree(source, destination)
    files = sum(1 for _ in destination.rglob("*") if _.is_file())
    return f"published {files} file(s) from {path} to http://{cfg.host}:{cfg.port}/p/{clean}/"


# --------------------------------------------------------------------- image

@tool("generate_image", "Generate an image from a description and save it in the workspace.",
      {"prompt": {"type": "string"}, "path": {"type": "string", "description": "Where to save the PNG."}},
      ["prompt"], risk="medium", category="media")
def generate_image(prompt: str, path: str = "image.png", ctx=None) -> str:
    if cfg.mock or not cfg.api_key:
        return "ERROR: image generation needs a real provider key (OPENAI_API_KEY); this run is mocked."
    target = _safe_path(path or "image.png")
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        resp = requests.post(
            f"{cfg.base_url}/images/generations",
            headers={"Authorization": f"Bearer {cfg.api_key}", "Content-Type": "application/json"},
            json={"model": cfg.image_model, "prompt": prompt, "size": "1024x1024", "n": 1},
            timeout=180,
        )
        resp.raise_for_status()
        payload = resp.json()["data"][0]
    except Exception as exc:  # noqa: BLE001
        return f"ERROR: image generation failed: {exc}"
    if payload.get("b64_json"):
        import base64
        target.write_bytes(base64.b64decode(payload["b64_json"]))
    elif payload.get("url"):
        target.write_bytes(requests.get(payload["url"], timeout=120).content)
    else:
        return f"ERROR: unexpected image response: {json.dumps(payload)[:200]}"
    return f"saved image to {target.relative_to(cfg.workspace)}"
