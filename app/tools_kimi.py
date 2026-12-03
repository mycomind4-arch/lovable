"""Code-work tools: paged reads, ripgrep-style search, glob paging, precise
edits, background shell tasks, multimodal reads and typed sub-agents.

These are the canonical implementations. Earlier versions of this repo
registered `read_file`, `grep`, `edit_file`, `find_files` and `run_shell` twice
in different modules, so import order silently decided which one ran; the
duplicates are gone and every name is registered exactly once.
"""

import base64
import fnmatch
import mimetypes
import os
import re
import threading
import time
import uuid
from pathlib import Path

from . import llm, sandbox
from .config import cfg
from .tools import _safe_path, tool

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", "dist", "build"}
MAX_READ_CHARS = 100_000


# ------------------------------------------------------------------ read_file

@tool("read_file",
      "Read a text file. Whole file by default; pass n_lines/line_offset to page through it "
      "and max_chars to cap the size. Negative line_offset counts back from the end.",
      {"path": {"type": "string"},
       "line_offset": {"type": "integer", "description": "0-based first line; negative counts from the end."},
       "n_lines": {"type": "integer", "description": "How many lines to return."},
       "max_chars": {"type": "integer", "description": "Character cap, default 100000."}},
      ["path"], risk="low", category="files")
def read_file(path: str, line_offset: int = 0, n_lines: int | None = None,
              max_chars: int = MAX_READ_CHARS, ctx=None) -> str:
    target = _safe_path(path)
    if not target.is_file():
        return f"ERROR: no such file: {path}"
    lines = target.read_text(errors="replace").splitlines()
    total = len(lines)
    cap = max(200, min(int(max_chars or MAX_READ_CHARS), MAX_READ_CHARS))

    if n_lines or line_offset:
        start = line_offset if line_offset >= 0 else max(total + line_offset, 0)
        start = min(max(start, 0), total)
        end = total if not n_lines else min(start + max(int(n_lines), 1), total)
        body = "\n".join(lines[start:end])
        if len(body) > cap:
            body = body[:cap] + "\n...[cut at max_chars]"
        return f"{body}\n\n[lines {start + 1}-{end} of {total}]"

    text = "\n".join(lines)
    if len(text) > cap:
        return text[:cap] + f"\n...[truncated at {cap} chars, file has {total} lines; use line_offset/n_lines]"
    return text


# ---------------------------------------------------------------- file writes

@tool("write_file", "Create or overwrite a text file in the workspace.",
      {"path": {"type": "string"}, "content": {"type": "string"}},
      ["path", "content"], risk="medium", category="files")
def write_file(path: str, content: str, ctx=None) -> str:
    target = _safe_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    return f"Wrote {len(content)} chars to {path}"


@tool("append_file", "Append text to a file, creating it if needed.",
      {"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"],
      risk="medium", category="files")
def append_file(path: str, content: str, ctx=None) -> str:
    target = _safe_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a") as handle:
        handle.write(content)
    return f"appended {len(content)} chars to {path}"


@tool("edit_file",
      "Replace exact text in a file. Fails when the text is missing or matches more than once, "
      "unless replace_all is true.",
      {"path": {"type": "string"}, "old": {"type": "string"}, "new": {"type": "string"},
       "replace_all": {"type": "boolean", "description": "Replace every occurrence."}},
      ["path", "old", "new"], risk="medium", category="files")
def edit_file(path: str, old: str, new: str, replace_all: bool = False, ctx=None) -> str:
    target = _safe_path(path)
    if not target.is_file():
        return f"ERROR: no such file: {path}"
    if old == new:
        return "ERROR: old and new are identical, nothing to do"
    text = target.read_text()
    hits = text.count(old)
    if hits == 0:
        return f"ERROR: that text does not appear in {path}. Read the file and copy the exact string."
    if hits > 1 and not replace_all:
        return (f"ERROR: that text appears {hits} times in {path}. "
                "Add surrounding context, or pass replace_all=true.")
    updated = text.replace(old, new) if replace_all else text.replace(old, new, 1)
    target.write_text(updated)
    return f"edited {path} (replaced {hits if replace_all else 1} occurrence(s))"


@tool("apply_patch",
      "Apply a unified diff to one file or several. Hunks are matched by context, so line "
      "numbers in the header are advisory. Returns per-file results.",
      {"patch": {"type": "string", "description": "Unified diff text (---/+++/@@ format)."}},
      ["patch"], risk="medium", category="files")
def apply_patch(patch: str, ctx=None) -> str:
    files = _parse_patch(patch)
    if not files:
        return "ERROR: no file hunks found in the patch"
    out = []
    for path, hunks in files.items():
        target = _safe_path(path)
        if not target.is_file():
            out.append(f"{path}: ERROR no such file")
            continue
        lines = target.read_text().splitlines()
        applied = 0
        for hunk in hunks:
            index = _find_hunk(lines, hunk["old"], hunk.get("start", 0))
            if index is None:
                out.append(f"{path}: hunk at line {hunk.get('start', 0)} did not match")
                continue
            lines[index:index + len(hunk["old"])] = hunk["new"]
            applied += 1
        if applied:
            target.write_text("\n".join(lines) + "\n")
        out.append(f"{path}: applied {applied}/{len(hunks)} hunk(s)")
    return "\n".join(out)


def _parse_patch(patch: str) -> dict[str, list[dict]]:
    files: dict[str, list[dict]] = {}
    current: str | None = None
    hunk: dict | None = None
    for raw in patch.splitlines():
        if raw.startswith("--- "):
            current = None
            continue
        if raw.startswith("+++ "):
            name = raw[4:].strip().split("\t")[0]
            current = name[2:] if name.startswith("b/") else name
            files.setdefault(current, [])
            hunk = None
            continue
        if raw.startswith("@@") and current:
            match = re.search(r"\+(\d+)", raw)
            hunk = {"start": int(match.group(1)) - 1 if match else 0, "old": [], "new": []}
            files[current].append(hunk)
            continue
        if hunk is None or current is None:
            continue
        if raw.startswith("-"):
            hunk["old"].append(raw[1:])
        elif raw.startswith("+"):
            hunk["new"].append(raw[1:])
        elif raw.startswith(" "):
            hunk["old"].append(raw[1:])
            hunk["new"].append(raw[1:])
    return {name: [h for h in hunks if h["old"] or h["new"]] for name, hunks in files.items()}


def _find_hunk(lines: list[str], old: list[str], hint: int) -> int | None:
    if not old:
        return min(max(hint, 0), len(lines))
    window = 40
    for start in range(max(hint - window, 0), min(hint + window, len(lines)) + 1):
        if lines[start:start + len(old)] == old:
            return start
    for start in range(len(lines) - len(old) + 1):
        if lines[start:start + len(old)] == old:
            return start
    return None


# ----------------------------------------------------------------------- grep

@tool("grep",
      "Search file contents with a regular expression, ripgrep style. "
      "output_mode: files_with_matches (default), content, or count_matches.",
      {"pattern": {"type": "string"},
       "path": {"type": "string", "description": "File or directory, default the workspace."},
       "glob": {"type": "string", "description": "Only files matching this glob, e.g. *.py"},
       "ignore_case": {"type": "boolean"},
       "output_mode": {"type": "string", "enum": ["files_with_matches", "content", "count_matches"]},
       "context": {"type": "integer", "description": "Lines of context around each match (content mode)."},
       "head_limit": {"type": "integer", "description": "Max result lines, default 60, 0 for no limit."}},
      ["pattern"], risk="low", category="files")
def grep(pattern: str, path: str = ".", glob: str | None = None, ignore_case: bool = False,
         output_mode: str = "files_with_matches", context: int = 0, head_limit: int = 60,
         ctx=None) -> str:
    root = _safe_path(path)
    flags = re.IGNORECASE if ignore_case else 0
    try:
        regex = re.compile(pattern, flags)
    except re.error as exc:
        return f"ERROR: invalid regex: {exc}"
    limit = 0 if head_limit == 0 else max(int(head_limit or 60), 1)
    mode = output_mode or "files_with_matches"
    pad = max(int(context or 0), 0)

    files = [root] if root.is_file() else [p for p in root.rglob("*") if p.is_file()]
    out: list[str] = []
    for file in files:
        if any(part in SKIP_DIRS for part in file.parts):
            continue
        rel = os.path.relpath(file, cfg.workspace)
        if glob and not fnmatch.fnmatch(file.name, glob) and not fnmatch.fnmatch(rel, glob):
            continue
        try:
            lines = file.read_text(errors="ignore").splitlines()
        except OSError:
            continue
        hits = [i for i, line in enumerate(lines) if regex.search(line)]
        if not hits:
            continue
        if mode == "files_with_matches":
            out.append(rel)
        elif mode == "count_matches":
            out.append(f"{rel}: {len(hits)}")
        else:
            for index in hits:
                if pad:
                    low, high = max(index - pad, 0), min(index + pad + 1, len(lines))
                    for j in range(low, high):
                        marker = ":" if j == index else "-"
                        out.append(f"{rel}{marker}{j + 1}{marker}{lines[j].strip()[:200]}")
                else:
                    out.append(f"{rel}:{index + 1}: {lines[index].strip()[:200]}")
                if limit and len(out) >= limit:
                    break
        if limit and len(out) >= limit:
            break

    if not out:
        return "no matches"
    if limit and len(out) >= limit:
        out.append("...[head_limit reached, raise it for more]")
    return "\n".join(out)


# ------------------------------------------------------------------ find_files

@tool("list_files", "List files and folders in the workspace (recursive, capped).",
      {"path": {"type": "string", "description": "Directory relative to the workspace."}},
      risk="low", category="files")
def list_files(path: str = ".", ctx=None) -> str:
    root = _safe_path(path)
    if not root.is_dir():
        return f"ERROR: not a directory: {path}"
    lines = []
    for current, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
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


@tool("find_files",
      "Find files by glob, newest first. Respects common ignore directories.",
      {"pattern": {"type": "string", "description": "Glob such as *.py or report*"},
       "path": {"type": "string", "description": "Directory to search, default the workspace."},
       "head_limit": {"type": "integer", "description": "Max results, default 100, 0 for no limit."},
       "offset": {"type": "integer", "description": "Skip this many results (paging)."}},
      ["pattern"], risk="low", category="files")
def find_files(pattern: str, path: str = ".", head_limit: int = 100, offset: int = 0, ctx=None) -> str:
    root = _safe_path(path)
    limit = 0 if head_limit == 0 else max(int(head_limit or 100), 1)
    found = []
    for candidate in root.rglob(pattern):
        if not candidate.is_file() or any(part in SKIP_DIRS for part in candidate.parts):
            continue
        try:
            found.append((candidate.stat().st_mtime, candidate))
        except OSError:
            continue
    if not found:
        return f"no files matching {pattern}"
    found.sort(key=lambda pair: pair[0], reverse=True)
    window = found[int(offset or 0):]
    page = window if not limit else window[:limit]
    lines = [str(p.relative_to(cfg.workspace)) for _, p in page]
    if limit and len(window) > limit:
        lines.append(f"...[{len(found)} matches, next offset {int(offset or 0) + limit}]")
    return "\n".join(lines)


# ---------------------------------------------------------------- read_media

@tool("read_media",
      "Send an image from the workspace to the model and ask a question about it.",
      {"path": {"type": "string", "description": "Image file, e.g. shots/page.png"},
       "question": {"type": "string", "description": "What to ask about it."}},
      ["path"], risk="low", category="media")
def read_media(path: str, question: str = "Describe this image.", ctx=None) -> str:
    target = _safe_path(path)
    if not target.is_file():
        return f"ERROR: no such file: {path}"
    mime = mimetypes.guess_type(target.name)[0] or ""
    if not mime.startswith("image/"):
        return f"ERROR: {path} is not an image ({mime or 'unknown type'})"
    data = target.read_bytes()
    if len(data) > 8_000_000:
        return "ERROR: image is larger than 8 MB, resize it first"
    return llm.describe_image(f"data:{mime};base64,{base64.b64encode(data).decode()}", question)


# ------------------------------------------------------------ background bash

_tasks: dict[str, dict] = {}
_task_lock = threading.Lock()


def _register_task(command: str, cwd: Path, description: str) -> str:
    task_id = uuid.uuid4().hex[:8]
    proc, confined = sandbox.popen(command, str(cwd))
    task = {"id": task_id, "command": command, "description": description, "proc": proc,
            "lines": [], "status": "running", "started": time.time(), "confined": confined}

    def reader() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            task["lines"].append(line.rstrip())
        proc.wait()
        task["status"] = f"exited({proc.returncode})"
        task["finished"] = time.time()

    threading.Thread(target=reader, daemon=True, name=f"task-{task_id}").start()
    with _task_lock:
        _tasks[task_id] = task
    return task_id


def _bash(command: str, cwd: str | None = None, timeout: int | None = None,
          run_in_background: bool = False, description: str = "") -> str:
    if not cfg.shell_enabled:
        return "ERROR: shell is disabled (SHELL_ENABLED=false)"
    workdir = _safe_path(cwd) if cwd else cfg.workspace
    if not Path(workdir).is_dir():
        return f"ERROR: not a directory: {cwd}"
    if run_in_background:
        task_id = _register_task(command, Path(workdir), description or command[:80])
        return (f"started background task {task_id}. "
                f"Poll it with shell_output(task_id='{task_id}').")
    proc, confined, error = sandbox.run(command, str(workdir), timeout or cfg.shell_timeout)
    if proc is None:
        return error
    out = (proc.stdout or "") + (("\n[stderr]\n" + proc.stderr) if proc.stderr else "")
    prefix = "" if confined else "[unconfined] "
    return f"{prefix}exit={proc.returncode}\n{out.strip()[:10000] or '(no output)'}"


@tool("bash",
      "Run a shell command. Foreground blocks and returns output; "
      "run_in_background returns a task id you poll with shell_output.",
      {"command": {"type": "string"},
       "cwd": {"type": "string", "description": "Working directory, default the workspace."},
       "timeout": {"type": "integer", "description": "Seconds, foreground only."},
       "run_in_background": {"type": "boolean"},
       "description": {"type": "string", "description": "What the background task does."}},
      ["command"], risk="high", category="machine")
def bash(command: str, cwd: str | None = None, timeout: int | None = None,
         run_in_background: bool = False, description: str = "", ctx=None) -> str:
    return _bash(command, cwd, timeout, run_in_background, description)


@tool("run_shell", "Run a shell command in the workspace and return stdout/stderr.",
      {"command": {"type": "string"}, "timeout": {"type": "integer"},
       "cwd": {"type": "string"}, "run_in_background": {"type": "boolean"}},
      ["command"], risk="high", category="machine")
def run_shell(command: str, timeout: int | None = None, cwd: str | None = None,
              run_in_background: bool = False, ctx=None) -> str:
    return _bash(command, cwd, timeout, run_in_background)


@tool("shell_output", "Read the output of a background task, and whether it finished.",
      {"task_id": {"type": "string"}, "tail": {"type": "integer", "description": "Last N lines, default 60."}},
      ["task_id"], risk="low", category="machine")
def shell_output(task_id: str, tail: int = 60, ctx=None) -> str:
    with _task_lock:
        task = _tasks.get(task_id)
    if not task:
        return f"ERROR: no task {task_id}"
    lines = task["lines"][-max(int(tail or 60), 1):]
    body = "\n".join(lines) or "(no output yet)"
    return f"task {task_id}: {task['status']}\n{body}"


@tool("shell_list", "List background shell tasks and their status.", {},
      risk="low", category="machine")
def shell_list(ctx=None) -> str:
    with _task_lock:
        tasks = list(_tasks.values())
    if not tasks:
        return "no background tasks"
    return "\n".join(f"{t['id']}: {t['status']} - {t['description'][:70]}" for t in tasks[-20:])


@tool("shell_kill", "Stop a background task.", {"task_id": {"type": "string"}}, ["task_id"],
      risk="medium", category="machine")
def shell_kill(task_id: str, ctx=None) -> str:
    with _task_lock:
        task = _tasks.get(task_id)
    if not task:
        return f"ERROR: no task {task_id}"
    try:
        task["proc"].terminate()
    except Exception as exc:  # noqa: BLE001
        return f"ERROR: {exc}"
    return f"stopped {task_id}"


# ------------------------------------------------------- typed sub-agents

SUBAGENTS = {
    "explore": {
        "prompt": "You are an exploration sub-agent. Read, search and fetch, then report findings "
                  "with exact file paths and line references. You cannot change anything.",
        "tools": {"read_file", "grep", "find_files", "list_files", "web_search", "fetch_url",
                  "entity_list", "describe_entity", "current_time", "read_plan", "kb_search"},
    },
    "coder": {
        "prompt": "You are an implementation sub-agent. Make the change, run it, verify the result, "
                  "and report what you changed and how you checked it.",
        "tools": {"read_file", "write_file", "edit_file", "append_file", "apply_patch", "list_files",
                  "find_files", "grep", "run_shell", "bash", "python", "current_time"},
    },
    "plan": {
        "prompt": "You are a planning sub-agent. Investigate enough to be concrete, then return a "
                  "numbered plan with the files and commands each step touches. Change nothing.",
        "tools": {"read_file", "grep", "find_files", "list_files", "web_search", "fetch_url",
                  "current_time", "read_plan", "kb_search"},
    },
}


@tool("task",
      "Delegate to a typed sub-agent: 'explore' (read-only research), 'coder' (makes changes) "
      "or 'plan' (returns a plan). It runs with its own context and returns only its answer.",
      {"subagent_type": {"type": "string", "enum": ["explore", "coder", "plan"]},
       "description": {"type": "string", "description": "Self-contained brief: goal, inputs, what to return."}},
      ["subagent_type", "description"], risk="medium", category="delegation")
def task(subagent_type: str, description: str, ctx=None) -> str:
    from .agent import run_task

    spec = SUBAGENTS.get((subagent_type or "explore").lower(), SUBAGENTS["explore"])
    depth = (ctx or {}).get("depth", 0)
    if depth >= cfg.max_depth:
        return "ERROR: maximum sub-agent depth reached, do this inline instead"
    prompt = f"{spec['prompt']}\n\nTask: {description}"
    return run_task(prompt, depth=depth + 1, allowed=set(spec["tools"]))
