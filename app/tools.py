"""The tool registry.

Every tool returns a string (that is what the model reads back). Tools never
raise: failures come back as "ERROR: ..." so the model can recover.

Each tool declares a risk level. The agent loop gates high-risk tools on a
human in `ask` mode and blocks mutating tools entirely in `plan` mode, so a new
shell-equivalent tool is covered the moment it is registered instead of relying
on somebody remembering to add its name to a list.
"""

import html
import json
import os
import re
import urllib.parse

import requests

from . import db, entities
from .config import RISK_LEVELS, cfg

TOOLS: dict[str, dict] = {}
MUTATING = {"medium", "high"}


def tool(name: str, description: str, params: dict, required: list[str] | None = None,
         risk: str = "low", category: str = "general"):
    """Register a tool. `risk` is low, medium or high."""
    if risk not in RISK_LEVELS:
        raise ValueError(f"unknown risk level: {risk}")

    def register(fn):
        TOOLS[name] = {
            "fn": fn,
            "risk": risk,
            "category": category,
            "schema": {
                "type": "function",
                "function": {
                    "name": name,
                    "description": description,
                    "parameters": {
                        "type": "object",
                        "properties": params,
                        "required": required or [],
                    },
                },
            },
        }
        return fn

    return register


def risk_of(name: str) -> str:
    return TOOLS.get(name, {}).get("risk", "high")


def is_mutating(name: str) -> bool:
    return risk_of(name) in MUTATING


def read_only_names() -> set[str]:
    return {name for name, entry in TOOLS.items() if entry["risk"] == "low"}


def catalogue() -> list[dict]:
    return [
        {"name": name, "risk": entry["risk"], "category": entry["category"],
         "description": entry["schema"]["function"]["description"].split(".")[0]}
        for name, entry in sorted(TOOLS.items())
    ]


def schemas(permitted: set[str] | None = None) -> list[dict]:
    if permitted is None:
        return [entry["schema"] for entry in TOOLS.values()]
    return [entry["schema"] for name, entry in TOOLS.items() if name in permitted]


def run(name: str, args: dict, ctx: dict) -> str:
    entry = TOOLS.get(name)
    if not entry:
        return f"ERROR: unknown tool '{name}'. Available: {', '.join(sorted(TOOLS))}"
    try:
        result = entry["fn"](ctx=ctx, **args)
    except TypeError as exc:
        return f"ERROR: bad arguments for {name}: {exc}"
    except Exception as exc:  # noqa: BLE001 - surfaced to the model
        return f"ERROR: {name} failed: {exc}"
    if not isinstance(result, str):
        result = json.dumps(result, indent=2, default=str)
    return result[:12000]


# ------------------------------------------------------------------- helpers

def _safe_path(relative: str) -> "os.PathLike":
    target = (cfg.workspace / (relative or ".")).resolve()
    if cfg.workspace not in target.parents and target != cfg.workspace:
        raise ValueError(f"path escapes the workspace: {relative}")
    return target


def _strip_html(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", raw)
    raw = re.sub(r"(?s)<[^>]+>", " ", raw)
    raw = html.unescape(raw)
    return re.sub(r"[ \t\r\f\v]+", " ", re.sub(r"\n{3,}", "\n\n", raw)).strip()


# ----------------------------------------------------------------- web tools

@tool("web_search", "Search the web and return titles, URLs and snippets.",
      {"query": {"type": "string"},
       "max_results": {"type": "integer", "description": "Default 5, max 10."}},
      ["query"], risk="low", category="web")
def web_search(query: str, max_results: int = 5, ctx=None) -> str:
    limit = max(1, min(int(max_results or 5), 10))
    try:
        if cfg.tavily_key:
            resp = requests.post(
                "https://api.tavily.com/search",
                json={"api_key": cfg.tavily_key, "query": query, "max_results": limit},
                timeout=30,
            )
            resp.raise_for_status()
            results = resp.json().get("results", [])
            return "\n\n".join(
                f"{r.get('title')}\n{r.get('url')}\n{(r.get('content') or '')[:300]}" for r in results
            ) or "no results"

        if cfg.brave_key:
            resp = requests.get(
                "https://api.search.brave.com/res/v1/web/search",
                params={"q": query, "count": limit},
                headers={"X-Subscription-Token": cfg.brave_key},
                timeout=30,
            )
            resp.raise_for_status()
            results = resp.json().get("web", {}).get("results", [])[:limit]
            return "\n\n".join(
                f"{r.get('title')}\n{r.get('url')}\n{(r.get('description') or '')[:300]}" for r in results
            ) or "no results"

        resp = requests.post(
            "https://html.duckduckgo.com/html/",
            data={"q": query},
            headers={"User-Agent": "Mozilla/5.0 (compatible; local-superagent/1.0)"},
            timeout=30,
        )
        resp.raise_for_status()
        blocks = re.findall(
            r'<a rel="nofollow" class="result__a" href="([^"]+)">(.*?)</a>.*?'
            r'class="result__snippet"[^>]*>(.*?)</a>',
            resp.text, re.S,
        )
        out = []
        for url, title, snippet in blocks[:limit]:
            if "uddg=" in url:
                url = urllib.parse.unquote(re.search(r"uddg=([^&]+)", url).group(1))
            out.append(f"{_strip_html(title)}\n{url}\n{_strip_html(snippet)[:300]}")
        return "\n\n".join(out) or (
            "no results (the search backend may be rate limiting; set TAVILY_API_KEY or BRAVE_API_KEY)"
        )
    except requests.RequestException as exc:
        return f"ERROR: search failed: {exc}"


@tool("fetch_url", "Fetch a web page and return its readable text.",
      {"url": {"type": "string"}, "max_chars": {"type": "integer"}},
      ["url"], risk="low", category="web")
def fetch_url(url: str, max_chars: int = 8000, ctx=None) -> str:
    if not url.startswith(("http://", "https://")):
        return "ERROR: url must start with http:// or https://"
    try:
        resp = requests.get(url, timeout=45, headers={"User-Agent": "Mozilla/5.0 (compatible; local-superagent/1.0)"})
        resp.raise_for_status()
    except requests.RequestException as exc:
        return f"ERROR: fetch failed: {exc}"
    text = _strip_html(resp.text)
    cap = max(500, min(int(max_chars or 8000), 40000))
    return text[:cap] + ("\n...[truncated]" if len(text) > cap else "")


@tool("http_request",
      "Call an HTTP API with any method, headers and body. Returns status and body text.",
      {"method": {"type": "string", "description": "GET, POST, PUT, PATCH, DELETE."},
       "url": {"type": "string"},
       "headers": {"type": "object", "description": "Request headers."},
       "body": {"type": "string", "description": "Raw request body."},
       "json": {"type": "object", "description": "JSON body, if the API wants JSON."}},
      ["method", "url"], risk="medium", category="web")
def http_request(method: str, url: str, headers: dict | None = None, body: str | None = None,
                 json: dict | None = None, ctx=None) -> str:
    if not url.startswith(("http://", "https://")):
        return "ERROR: url must start with http:// or https://"
    try:
        resp = requests.request(
            method.upper(), url, headers=headers or {}, data=body,
            json=json, timeout=60,
        )
    except requests.RequestException as exc:
        return f"ERROR: request failed: {exc}"
    text = resp.text[:8000]
    return f"status={resp.status_code}\n{text}"


# -------------------------------------------------------------- memory tools

@tool("save_memory",
      "Save a durable fact, preference, instruction or decision so it is remembered in every future "
      "conversation. Saving something already known updates it instead of duplicating it. "
      "Pass `replaces` with an id to correct an older memory.",
      {"content": {"type": "string"},
       "kind": {"type": "string", "enum": ["fact", "preference", "instruction", "decision"]},
       "category": {"type": "string", "description": "Short topic, e.g. work, family, project-x."},
       "importance": {"type": "integer", "description": "1 (trivia) to 5 (never forget). Default 3."},
       "pinned": {"type": "boolean", "description": "Always include in context."},
       "replaces": {"type": "string", "description": "Id of an outdated memory this corrects."}},
      ["content"], risk="low", category="memory")
def save_memory(content: str, kind: str = "fact", category: str = "", importance: int = 3,
                pinned: bool = False, replaces: str = "", ctx=None) -> str:
    from . import memory
    try:
        result = memory.remember(content, kind, category, importance, pinned, source="agent",
                                 conversation_id=(ctx or {}).get("conversation_id"),
                                 replaces=replaces or None)
    except ValueError as exc:
        return f"ERROR: {exc}"
    row = result["memory"]
    return f"{result['action'].capitalize()} memory {row['id']}: {row['content'][:160]}"


@tool("search_memory",
      "Find saved memories relevant to a query, best match first. Includes summaries of past conversations.",
      {"query": {"type": "string"},
       "kind": {"type": "string", "enum": ["fact", "preference", "instruction", "decision", "episode"]}},
      ["query"], risk="low", category="memory")
def search_memory(query: str, kind: str = "", ctx=None) -> str:
    from . import memory
    rows = memory.recall(query, limit=15, kinds=[kind] if kind else None, touch=True)
    if not rows:
        return "no matching memories"
    return "\n".join(f"{m['id']} [{m['kind']}{'/' + m['category'] if m.get('category') else ''}"
                     f"{' pinned' if m.get('pinned') else ''}] {m['content']}" for m in rows)


@tool("update_memory", "Edit a saved memory: its wording, category, importance, or whether it is pinned.",
      {"id": {"type": "string"}, "content": {"type": "string"}, "category": {"type": "string"},
       "importance": {"type": "integer"}, "pinned": {"type": "boolean"}},
      ["id"], risk="medium", category="memory")
def update_memory(id: str, content: str | None = None, category: str | None = None,  # noqa: A002
                  importance: int | None = None, pinned: bool | None = None, ctx=None) -> str:
    from . import memory
    row = memory.update(id, content=content, category=category, importance=importance, pinned=pinned)
    return f"updated {id}: {row['content'][:160]}" if row else f"ERROR: no memory {id}"


@tool("forget_memory", "Delete one saved memory by id.",
      {"id": {"type": "string"}}, ["id"], risk="medium", category="memory")
def forget_memory(id: str, ctx=None) -> str:  # noqa: A002
    from . import memory
    return f"forgot {id}" if memory.forget(id) else f"ERROR: no memory {id}"


@tool("current_time", "Current UTC date and time.", {}, risk="low", category="machine")
def current_time(ctx=None) -> str:
    import time
    return time.strftime("%Y-%m-%d %H:%M:%S UTC (%A)", time.gmtime())


# ------------------------------------------------------------ entity storage

@tool("entity_create", "Create a record of a kind. Fields are validated when the kind has a schema.",
      {"kind": {"type": "string", "description": "Table name, e.g. Lead, Note or Task."},
       "data": {"type": "object", "description": "Field values."}},
      ["kind", "data"], risk="medium", category="records")
def entity_create(kind: str, data: dict, ctx=None) -> str:
    try:
        return json.dumps(entities.create(kind, data), indent=2, default=str)
    except ValueError as exc:
        return f"ERROR: {exc}"


@tool("entity_list", "List records of a kind, newest first.",
      {"kind": {"type": "string"}, "limit": {"type": "integer"}}, ["kind"],
      risk="low", category="records")
def entity_list(kind: str, limit: int = 50, ctx=None) -> str:
    rows = db.entity_list(kind, int(limit or 50))
    return json.dumps(rows, indent=2, default=str) if rows else f"no records of kind {kind}"


@tool("entity_get", "Fetch one record by id.", {"id": {"type": "string"}}, ["id"],
      risk="low", category="records")
def entity_get(id: str, ctx=None) -> str:  # noqa: A002 - model-facing name
    row = db.entity_get(id)
    return json.dumps(row, indent=2, default=str) if row else f"ERROR: no record {id}"


@tool("entity_update", "Merge fields into an existing record, validated against its schema.",
      {"id": {"type": "string"}, "data": {"type": "object"}}, ["id", "data"],
      risk="medium", category="records")
def entity_update(id: str, data: dict, ctx=None) -> str:  # noqa: A002
    try:
        row = entities.update(id, data)
    except ValueError as exc:
        return f"ERROR: {exc}"
    return json.dumps(row, indent=2, default=str) if row else f"ERROR: no record {id}"


@tool("entity_delete", "Delete a record by id.", {"id": {"type": "string"}}, ["id"],
      risk="high", category="records")
def entity_delete(id: str, ctx=None) -> str:  # noqa: A002
    db.entity_delete(id)
    return f"deleted {id}"


@tool("describe_entity", "Show the schema for a record kind, or list every kind.",
      {"kind": {"type": "string", "description": "Leave empty to list every kind."}},
      risk="low", category="records")
def describe_entity(kind: str = "", ctx=None) -> str:
    if not kind:
        return "kinds with schemas: " + (", ".join(entities.kinds()) or "none") + " (other kinds are free-form)"
    return entities.describe(kind)


# ------------------------------------------------------------- skill loading

def _skill_index() -> list[tuple[str, str]]:
    index = []
    if cfg.skills_dir.is_dir():
        for path in sorted(cfg.skills_dir.glob("*.md")):
            first = ""
            for line in path.read_text().splitlines():
                if line.strip() and not line.startswith(("#", "---", "name:", "description:")):
                    first = line.strip()
                    break
            index.append((path.stem, first[:100]))
    return index


@tool("list_skills", "List reusable skills available to load on demand.", {},
      risk="low", category="skills")
def list_skills(ctx=None) -> str:
    skills = _skill_index()
    return "\n".join(f"- {name}: {desc}" for name, desc in skills) or "no skills installed"


@tool("use_skill", "Load the full instructions of a skill before following it.",
      {"name": {"type": "string"}}, ["name"], risk="low", category="skills")
def use_skill(name: str, ctx=None) -> str:
    safe = re.sub(r"[^A-Za-z0-9_-]", "", os.path.basename(str(name or "")))
    path = (cfg.skills_dir / f"{safe}.md").resolve()
    if cfg.skills_dir.resolve() not in path.parents:
        return f"ERROR: invalid skill name '{name}'"
    if not safe or not path.is_file():
        return f"ERROR: no skill '{name}'. Available: {', '.join(n for n, _ in _skill_index())}"
    return path.read_text()[:12000]


# ---------------------------------------------------------------- workflows

@tool("create_workflow",
      "Schedule a recurring job. The prompt is sent to you as a new conversation on that cron.",
      {"name": {"type": "string"},
       "cron": {"type": "string", "description": "5-field cron, e.g. '0 8 * * *' for 08:00 daily."},
       "prompt": {"type": "string", "description": "What to do when it fires."}},
      ["name", "cron", "prompt"], risk="high", category="workflows")
def create_workflow(name: str, cron: str, prompt: str, ctx=None) -> str:
    from .scheduler import parse_cron, reload_jobs
    try:
        parse_cron(cron)
    except ValueError as exc:
        return f"ERROR: {exc}"
    row = db.create_workflow(name, cron, prompt)
    reload_jobs()
    return f"Created workflow '{name}' ({cron}). id={row['id']}"


@tool("list_workflows", "List scheduled workflows and their last run.", {},
      risk="low", category="workflows")
def list_workflows(ctx=None) -> str:
    rows = db.list_workflows()
    if not rows:
        return "no workflows"
    return "\n".join(
        f"- {r['name']} [{r['cron']}] enabled={bool(r['enabled'])} last_run={r['last_run_at'] or 'never'}"
        for r in rows
    )


@tool("delete_workflow", "Delete a scheduled workflow by name or id.", {"id_or_name": {"type": "string"}},
      ["id_or_name"], risk="high", category="workflows")
def delete_workflow(id_or_name: str, ctx=None) -> str:
    from .scheduler import reload_jobs
    for row in db.list_workflows():
        if id_or_name in (row["id"], row["name"]):
            db.delete_workflow(row["id"])
            reload_jobs()
            return f"deleted workflow {row['name']}"
    return f"ERROR: no workflow matching {id_or_name}"


# --------------------------------------------------------------- delegation

@tool("delegate",
      "Hand a self-contained subtask to a fresh sub-agent and get its final answer back. "
      "Use for parallel or noisy research; the sub-agent has the same tools.",
      {"task": {"type": "string", "description": "Complete brief: goal, inputs, and what to return."}},
      ["task"], risk="medium", category="delegation")
def delegate(task: str, ctx=None) -> str:
    from .agent import run_task
    depth = (ctx or {}).get("depth", 0)
    if depth >= cfg.max_depth:
        return "ERROR: maximum sub-agent depth reached, do this inline instead"
    return run_task(task, depth=depth + 1)


# Modules that register extra tools on import. Keep at the bottom: they import
# this module for the decorator, so TOOLS and tool() must already exist.
from . import (  # noqa: E402,F401
    browser_tools,
    tools_capabilities,
    tools_devtools,
    tools_discovery,
    tools_evolution,
    tools_extra,
    tools_github,
    tools_jobs,
    tools_kimi,
    tools_policy,
    tools_schedule,
    tools_v2,
)
