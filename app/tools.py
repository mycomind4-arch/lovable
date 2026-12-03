"""The tool registry.

Every tool returns a string (that is what the model reads back). Tools never
raise: failures come back as "ERROR: ..." so the model can recover.
"""

import html
import json
import os
import re
import subprocess
import urllib.parse

import requests

from . import db, entities
from .config import cfg

TOOLS: dict[str, dict] = {}


def tool(name: str, description: str, params: dict, required: list[str] | None = None):
    def register(fn):
        TOOLS[name] = {
            "fn": fn,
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


# ---------------------------------------------------------------- file tools

@tool("read_file", "Read a UTF-8 text file from the workspace.",
      {"path": {"type": "string", "description": "Path relative to the workspace."}},
      ["path"])
def read_file(path: str, ctx=None) -> str:
    target = _safe_path(path)
    if not target.is_file():
        return f"ERROR: no such file: {path}"
    text = target.read_text(errors="replace")
    return text[:20000] + ("\n...[truncated]" if len(text) > 20000 else "")


@tool("write_file", "Create or overwrite a text file in the workspace.",
      {"path": {"type": "string"}, "content": {"type": "string"}},
      ["path", "content"])
def write_file(path: str, content: str, ctx=None) -> str:
    target = _safe_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    return f"Wrote {len(content)} chars to {path}"


@tool("list_files", "List files and folders in the workspace (recursive, capped).",
      {"path": {"type": "string", "description": "Directory relative to the workspace."}})
def list_files(path: str = ".", ctx=None) -> str:
    root = _safe_path(path)
    if not root.is_dir():
        return f"ERROR: not a directory: {path}"
    lines = []
    for current, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in {".git", "__pycache__", "node_modules", ".venv"}]
        depth = len(os.path.relpath(current, root).split(os.sep)) - 1
        if depth > 3:
            dirs[:] = []
            continue
        lines.append(f"{'  ' * max(depth, 0)}{os.path.basename(current) or '.'}/")
        for name in sorted(files)[:40]:
            lines.append(f"{'  ' * (depth + 1)}{name}")
        if len(lines) > 300:
            lines.append("...[truncated]")
            break
    return "\n".join(lines) or "(empty)"


@tool("grep", "Search file contents with a regular expression.",
      {"pattern": {"type": "string"},
       "path": {"type": "string", "description": "File or directory, default the workspace."},
       "include": {"type": "string", "description": "Only files matching this suffix, e.g. .py"}})
def grep(pattern: str, path: str = ".", include: str | None = None, ctx=None) -> str:
    root = _safe_path(path)
    try:
        regex = re.compile(pattern)
    except re.error as exc:
        return f"ERROR: invalid regex: {exc}"
    hits: list[str] = []
    files = [root] if root.is_file() else [p for p in root.rglob("*") if p.is_file()]
    for file in files:
        if include and not str(file).endswith(include):
            continue
        if any(part in {".git", "__pycache__", "node_modules", ".venv"} for part in file.parts):
            continue
        try:
            for number, line in enumerate(file.read_text(errors="ignore").splitlines(), 1):
                if regex.search(line):
                    rel = os.path.relpath(file, cfg.workspace)
                    hits.append(f"{rel}:{number}: {line.strip()[:200]}")
                    if len(hits) >= 60:
                        return "\n".join(hits) + "\n...[truncated]"
        except OSError:
            continue
    return "\n".join(hits) or "no matches"


@tool("run_shell", "Run a shell command in the workspace and return stdout/stderr.",
      {"command": {"type": "string"},
       "timeout": {"type": "integer", "description": "Seconds, default from config."}},
      ["command"])
def run_shell(command: str, timeout: int | None = None, ctx=None) -> str:
    if not cfg.shell_enabled:
        return "ERROR: shell is disabled (SHELL_ENABLED=false)"
    try:
        proc = subprocess.run(
            command, shell=True, cwd=str(cfg.workspace), capture_output=True, text=True,
            timeout=timeout or cfg.shell_timeout,
        )
    except subprocess.TimeoutExpired:
        return f"ERROR: command timed out after {timeout or cfg.shell_timeout}s"
    out = (proc.stdout or "") + (("\n[stderr]\n" + proc.stderr) if proc.stderr else "")
    return f"exit={proc.returncode}\n{out.strip()[:10000] or '(no output)'}"


# ----------------------------------------------------------------- web tools

@tool("web_search", "Search the web and return titles, URLs and snippets.",
      {"query": {"type": "string"},
       "max_results": {"type": "integer", "description": "Default 5, max 10."}},
      ["query"])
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
      ["url"])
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


# -------------------------------------------------------------- memory tools

@tool("save_memory", "Save a durable fact, preference, instruction or decision about the user.",
      {"content": {"type": "string"},
       "kind": {"type": "string", "enum": ["fact", "preference", "instruction", "decision"]}},
      ["content"])
def save_memory(content: str, kind: str = "fact", ctx=None) -> str:
    row = db.save_memory(content, kind)
    return f"Saved memory {row['id']}: {content[:160]}"


@tool("search_memory", "Search saved memories by keyword.",
      {"query": {"type": "string"}}, ["query"])
def search_memory(query: str, ctx=None) -> str:
    needle = query.lower()
    rows = [m for m in db.list_memories(400) if needle in m["content"].lower()]
    if not rows:
        return "no matching memories"
    return "\n".join(f"[{m['kind']}] {m['content']}" for m in rows[:20])


@tool("current_time", "Current UTC date and time.", {})
def current_time(ctx=None) -> str:
    import time
    return time.strftime("%Y-%m-%d %H:%M:%S UTC (%A)", time.gmtime())


# ------------------------------------------------------------ entity storage

@tool("entity_create", "Create a record of a kind. Fields are validated when the kind has a schema.",
      {"kind": {"type": "string", "description": "Table name, e.g. Lead, Note or Task."},
       "data": {"type": "object", "description": "Field values."}},
      ["kind", "data"])
def entity_create(kind: str, data: dict, ctx=None) -> str:
    try:
        return json.dumps(entities.create(kind, data), indent=2, default=str)
    except ValueError as exc:
        return f"ERROR: {exc}"


@tool("entity_list", "List records of a kind, newest first.",
      {"kind": {"type": "string"}, "limit": {"type": "integer"}}, ["kind"])
def entity_list(kind: str, limit: int = 50, ctx=None) -> str:
    rows = db.entity_list(kind, int(limit or 50))
    return json.dumps(rows, indent=2, default=str) if rows else f"no records of kind {kind}"


@tool("entity_get", "Fetch one record by id.", {"id": {"type": "string"}}, ["id"])
def entity_get(id: str, ctx=None) -> str:  # noqa: A002 - model-facing name
    row = db.entity_get(id)
    return json.dumps(row, indent=2, default=str) if row else f"ERROR: no record {id}"


@tool("entity_update", "Merge fields into an existing record, validated against its schema.",
      {"id": {"type": "string"}, "data": {"type": "object"}}, ["id", "data"])
def entity_update(id: str, data: dict, ctx=None) -> str:  # noqa: A002
    try:
        row = entities.update(id, data)
    except ValueError as exc:
        return f"ERROR: {exc}"
    return json.dumps(row, indent=2, default=str) if row else f"ERROR: no record {id}"


@tool("entity_delete", "Delete a record by id.", {"id": {"type": "string"}}, ["id"])
def entity_delete(id: str, ctx=None) -> str:  # noqa: A002
    db.entity_delete(id)
    return f"deleted {id}"


@tool("describe_entity", "Show the schema for a record kind, or list every kind.",
      {"kind": {"type": "string", "description": "Leave empty to list all kinds."}})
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


@tool("list_skills", "List reusable skills available to load on demand.", {})
def list_skills(ctx=None) -> str:
    skills = _skill_index()
    return "\n".join(f"- {name}: {desc}" for name, desc in skills) or "no skills installed"


@tool("use_skill", "Load the full instructions of a skill before following it.",
      {"name": {"type": "string"}}, ["name"])
def use_skill(name: str, ctx=None) -> str:
    path = cfg.skills_dir / f"{name}.md"
    if not path.is_file():
        return f"ERROR: no skill '{name}'. Available: {', '.join(n for n, _ in _skill_index())}"
    return path.read_text()[:12000]


# ---------------------------------------------------------------- workflows

@tool("create_workflow",
      "Schedule a recurring job. The prompt is sent to you as a new conversation on that cron.",
      {"name": {"type": "string"},
       "cron": {"type": "string", "description": "5-field cron, e.g. '0 8 * * *' for 08:00 daily."},
       "prompt": {"type": "string", "description": "What to do when it fires."}},
      ["name", "cron", "prompt"])
def create_workflow(name: str, cron: str, prompt: str, ctx=None) -> str:
    from .scheduler import reload_jobs
    row = db.create_workflow(name, cron, prompt)
    reload_jobs()
    return f"Created workflow '{name}' ({cron}). id={row['id']}"


@tool("list_workflows", "List scheduled workflows and their last run.", {})
def list_workflows(ctx=None) -> str:
    rows = db.list_workflows()
    if not rows:
        return "no workflows"
    return "\n".join(
        f"- {r['name']} [{r['cron']}] enabled={bool(r['enabled'])} last_run={r['last_run_at'] or 'never'}"
        for r in rows
    )


@tool("delete_workflow", "Delete a scheduled workflow by name or id.", {"id_or_name": {"type": "string"}},
      ["id_or_name"])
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
      ["task"])
def delegate(task: str, ctx=None) -> str:
    from .agent import run_task
    depth = (ctx or {}).get("depth", 0)
    if depth >= cfg.max_depth:
        return "ERROR: maximum sub-agent depth reached, do this inline instead"
    return run_task(task, depth=depth + 1)


# Modules that register extra tools on import. Keep at the bottom: they import
# this module for the decorator, so TOOLS and tool() must already exist.
from . import browser_tools, tools_extra, tools_kimi  # noqa: E402,F401
