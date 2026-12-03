"""Capability layer: checkpoints, knowledge base, documents, wide research,
app building, publishing and system introspection."""

import json
import shutil

from . import appbuilder, db, documents, knowledge, research, sandbox, security, snapshots
from .config import cfg
from .tools import _safe_path, tool

# ---------------------------------------------------------------- checkpoints

@tool("snapshot", "Save a checkpoint of the whole workspace so you can rewind to it later.",
      {"label": {"type": "string", "description": "What this checkpoint is before."}},
      risk="medium", category="checkpoints")
def snapshot(label: str = "checkpoint", ctx=None) -> str:
    try:
        row = snapshots.create(label, (ctx or {}).get("conversation_id"))
    except Exception as exc:  # noqa: BLE001
        return f"ERROR: {exc}"
    return f"checkpoint {row['id']} saved ({row['files']} files, {row['bytes']} bytes): {row['label']}"


@tool("rewind", "Restore the workspace to a checkpoint, discarding later changes.",
      {"id": {"type": "string", "description": "Checkpoint id. Leave empty for the most recent one."}},
      risk="high", category="checkpoints")
def rewind(id: str = "", ctx=None) -> str:  # noqa: A002
    rows = snapshots.list_snapshots(limit=50)
    if not rows:
        return "ERROR: there are no checkpoints yet"
    target = id or rows[0]["id"]
    match = next((row for row in rows if row["id"] == target), None)
    if not match:
        return f"ERROR: no checkpoint {target}. Recent: " + ", ".join(r["id"] for r in rows[:5])
    try:
        snapshots.restore(match["id"])
    except Exception as exc:  # noqa: BLE001
        return f"ERROR: {exc}"
    return f"workspace restored to {match['id']} ({match['label']})"


@tool("list_snapshots", "List workspace checkpoints, newest first.", {},
      risk="low", category="checkpoints")
def list_snapshots(ctx=None) -> str:
    rows = snapshots.list_snapshots(limit=30, conversation_id=(ctx or {}).get("conversation_id"))
    if not rows:
        return "no checkpoints yet"
    return "\n".join(f"{row['id']}  {row['created_at']}  {row['files']} files  {row['label']}"
                     for row in rows)


@tool("snapshot_diff", "Show which files appeared or disappeared since a checkpoint.",
      {"id": {"type": "string"}}, ["id"], risk="low", category="checkpoints")
def snapshot_diff(id: str, ctx=None) -> str:  # noqa: A002
    try:
        return json.dumps(snapshots.diff(id), indent=2)
    except Exception as exc:  # noqa: BLE001
        return f"ERROR: {exc}"


# ------------------------------------------------------------- knowledge base

@tool("kb_add", "Add a document to the local knowledge base so it can be searched later.",
      {"title": {"type": "string"}, "text": {"type": "string"},
       "source": {"type": "string", "description": "Where it came from, e.g. a URL."}},
      ["title", "text"], risk="medium", category="knowledge")
def kb_add(title: str, text: str, source: str = "manual", ctx=None) -> str:
    result = knowledge.add(title, text, source)
    if "error" in result:
        return f"ERROR: {result['error']}"
    return f"indexed '{result['title']}' as {result['chunks']} chunk(s), id={result['id']}"


@tool("kb_add_file", "Index a workspace file in the knowledge base.",
      {"path": {"type": "string"}, "title": {"type": "string"}}, ["path"],
      risk="medium", category="knowledge")
def kb_add_file(path: str, title: str = "", ctx=None) -> str:
    result = knowledge.add_file(_safe_path(path), title or None)
    if "error" in result:
        return f"ERROR: {result['error']}"
    return f"indexed '{result['title']}' as {result['chunks']} chunk(s)"


@tool("kb_search", "Search the knowledge base with BM25 ranking and get the best passages.",
      {"query": {"type": "string"}, "limit": {"type": "integer"}},
      ["query"], risk="low", category="knowledge")
def kb_search(query: str, limit: int = 5, ctx=None) -> str:
    hits = knowledge.search(query, limit)
    if not hits:
        return "no matches in the knowledge base"
    return "\n\n".join(
        f"[{hit['score']}] {hit['title']} (chunk {hit['chunk']})\n{hit['text'][:700]}" for hit in hits
    )


@tool("kb_list", "List knowledge base documents and index size.", {},
      risk="low", category="knowledge")
def kb_list(ctx=None) -> str:
    docs = knowledge.documents()
    if not docs:
        return "the knowledge base is empty"
    stats = knowledge.stats()
    lines = [f"{len(docs)} documents, {stats['chunks']} chunks, {stats['chars']} chars"]
    lines += [f"- {doc['id']}  {doc['title']}  ({doc['chars']} chars, {doc['source']})" for doc in docs[:40]]
    return "\n".join(lines)


@tool("kb_delete", "Remove a document from the knowledge base.",
      {"id": {"type": "string"}}, ["id"], risk="medium", category="knowledge")
def kb_delete(id: str, ctx=None) -> str:  # noqa: A002
    knowledge.remove(id)
    return f"removed {id}"


# ------------------------------------------------------------------ documents

@tool("create_document",
      "Write a real document file. Choose the extension to choose the format: "
      ".docx (Word), .pptx (slides), .xlsx (spreadsheet), .pdf, .html or .md.",
      {"path": {"type": "string", "description": "e.g. reports/q3.docx"},
       "title": {"type": "string"},
       "markdown": {"type": "string", "description": "Body in markdown. '## ' starts a slide or section."},
       "rows": {"type": "array", "items": {"type": "object"},
                "description": "For .xlsx: rows as objects."}},
      ["path", "title"], risk="medium", category="documents")
def create_document(path: str, title: str, markdown: str = "", rows: list | None = None,
                    ctx=None) -> str:
    target = _safe_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    return documents.create(str(target), title, markdown, rows)


# ------------------------------------------------------------------- research

@tool("research",
      "Wide research: fan out several searches in parallel, read the best pages, and return one "
      "cited answer. Use for questions that need more than a single search.",
      {"question": {"type": "string"},
       "queries": {"type": "array", "items": {"type": "string"},
                   "description": "Optional specific searches. Defaults to the question itself."},
       "max_pages": {"type": "integer", "description": "How many pages to read, default 6."}},
      ["question"], risk="medium", category="research")
def research_tool(question: str, queries: list | None = None, max_pages: int = 6, ctx=None) -> str:
    return research.wide(question, queries, max_pages=max(1, min(int(max_pages or 6), 12)))


# ---------------------------------------------------------------- app builder

@tool("scaffold_app",
      "Create a new project from a template: vite-react, next, fastapi or static.",
      {"name": {"type": "string", "description": "Folder name inside the workspace."},
       "template": {"type": "string", "enum": ["vite-react", "next", "fastapi", "static"]},
       "title": {"type": "string"}},
      ["name"], risk="medium", category="appbuilder")
def scaffold_app(name: str, template: str = "vite-react", title: str = "", ctx=None) -> str:
    return appbuilder.scaffold(name, template, title)


@tool("dev_server", "Install dependencies if needed and start a project's dev server in the background.",
      {"project": {"type": "string"}, "port": {"type": "integer"},
       "install": {"type": "boolean", "description": "Run npm install first. Default true."}},
      ["project"], risk="high", category="appbuilder")
def dev_server(project: str, port: int = 5173, install: bool = True, ctx=None) -> str:
    return appbuilder.dev(project, int(port or 5173), install)


@tool("build_app", "Install dependencies and produce a production build of a project.",
      {"project": {"type": "string"}}, ["project"], risk="medium", category="appbuilder")
def build_app(project: str, ctx=None) -> str:
    return appbuilder.build(project)


@tool("preview_app", "Build if needed and serve a project at /p/<slug>/ on this server.",
      {"project": {"type": "string"}, "slug": {"type": "string"}, "build_first": {"type": "boolean"}},
      ["project"], risk="medium", category="appbuilder")
def preview_app(project: str, slug: str = "", build_first: bool = True, ctx=None) -> str:
    return appbuilder.preview(project, slug, build_first)


@tool("git_publish", "Create a GitHub repository for a project and push it.",
      {"project": {"type": "string"}, "repo": {"type": "string"},
       "private": {"type": "boolean", "description": "Default true."},
       "message": {"type": "string"}},
      ["project", "repo"], risk="high", category="appbuilder")
def git_publish(project: str, repo: str, private: bool = True, message: str = "Initial commit",
                ctx=None) -> str:
    return appbuilder.git_publish(project, repo, private, message)


@tool("deploy_app", "Deploy a project's build to Netlify or Vercel.",
      {"project": {"type": "string"}, "target": {"type": "string", "enum": ["netlify", "vercel"]},
       "site": {"type": "string", "description": "Existing site name or id, optional."}},
      ["project"], risk="high", category="appbuilder")
def deploy_app(project: str, target: str = "netlify", site: str = "", ctx=None) -> str:
    return appbuilder.deploy(project, target, site)


# --------------------------------------------------------------------- system

@tool("sandbox_status", "Report whether shell commands are confined and how.", {},
      risk="low", category="system")
def sandbox_status(ctx=None) -> str:
    return json.dumps(sandbox.status(), indent=2)


@tool("system_status",
      "Report disk use, database size, tool count, spend, mode and security posture.", {},
      risk="low", category="system")
def system_status(ctx=None) -> str:
    usage = db.usage_summary()
    total, used, free = shutil.disk_usage(str(cfg.workspace))
    db_size = cfg.db_path.stat().st_size if cfg.db_path.exists() else 0
    return json.dumps({
        "mode": cfg.mode,
        "model": cfg.model,
        "provider": cfg.provider,
        "tools": len(__import__("app.tools", fromlist=["TOOLS"]).TOOLS),
        "shell": {"enabled": cfg.shell_enabled, **sandbox.status()},
        "workspace": {"path": str(cfg.workspace), "free_bytes": free, "total_bytes": total},
        "database_bytes": db_size,
        "conversations": len(db.list_conversations()),
        "memories": len(db.list_memories(1000)),
        "knowledge": knowledge.stats(),
        "usage": usage,
        "auth": security.describe_auth(),
    }, indent=2)


@tool("audit_log", "Show the most recent audited actions on this machine.",
      {"limit": {"type": "integer"}}, risk="low", category="system")
def audit_log(limit: int = 30, ctx=None) -> str:
    rows = db.list_audit(max(1, min(int(limit or 30), 200)))
    if not rows:
        return "the audit log is empty"
    return "\n".join(f"{row['created_at']}  {row['actor']}  {row['action']}  {row['detail']}" for row in rows)
