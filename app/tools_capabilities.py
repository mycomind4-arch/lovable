"""Capability Foundry: safely stage proposed extensions without self-installation.

Generated source is stored as inert text under DATA_DIR/capability_staging.
It is never imported or executed by this module.
"""
import ast
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from . import db
from .config import cfg
from .tools import tool

KIND = "capability_proposal"
MAX_FILE_BYTES = 100_000


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _get(proposal_id: str) -> dict | None:
    row = db.entity_get(proposal_id)
    return row if row and row.get("kind") == KIND else None


@tool("capability_propose",
      "Record a missing capability and its intended behavior, user value, constraints and acceptance tests. "
      "Use Capability Foundry when a new tool or extension would materially improve the agent.",
      {"name": {"type": "string"}, "problem": {"type": "string"},
       "behavior": {"type": "string"}, "acceptance_criteria": {"type": "string"},
       "risk_notes": {"type": "string"}},
      ["name", "problem", "behavior"], risk="medium", category="capabilities")
def capability_propose(name: str, problem: str, behavior: str,
                       acceptance_criteria: str = "", risk_notes: str = "", ctx=None) -> str:
    if not all(str(v).strip() for v in (name, problem, behavior)):
        return "ERROR: name, problem and behavior are required"
    row = db.entity_create(KIND, {
        "name": name.strip()[:120], "problem": problem.strip()[:3000],
        "behavior": behavior.strip()[:5000],
        "acceptance_criteria": acceptance_criteria.strip()[:3000],
        "risk_notes": risk_notes.strip()[:3000],
        "status": "proposed", "created_at": _now(), "updated_at": _now(),
        "activation": "manual owner review required",
    })
    db.audit("capability.proposed", f"{row['id']}: {row['name']}")
    return json.dumps(row, indent=2)


@tool("capability_stage",
      "Stage source code and tests for an existing Capability Foundry proposal. "
      "Files are inert artifacts: Python is syntax-checked only, never imported or executed. "
      "Staging does not install or activate the capability.",
      {"proposal_id": {"type": "string"}, "module_code": {"type": "string"},
       "tests_code": {"type": "string"}, "filename": {"type": "string"}},
      ["proposal_id", "module_code"], risk="medium", category="capabilities")
def capability_stage(proposal_id: str, module_code: str, tests_code: str = "",
                     filename: str = "capability.py", ctx=None) -> str:
    proposal = _get(proposal_id)
    if not proposal:
        return f"ERROR: no capability proposal {proposal_id}"
    safe_name = re.sub(r"[^A-Za-z0-9_-]", "_", Path(filename).stem)[:60] or "capability"
    files = {f"{safe_name}.py": module_code}
    if tests_code.strip():
        files[f"test_{safe_name}.py"] = tests_code
    for name, content in files.items():
        if not isinstance(content, str) or not content.strip():
            return f"ERROR: {name} is empty"
        if len(content.encode("utf-8")) > MAX_FILE_BYTES:
            return f"ERROR: {name} exceeds the {MAX_FILE_BYTES}-byte staging limit"
        try:
            ast.parse(content, filename=name)
        except SyntaxError as exc:
            return f"ERROR: {name} has a Python syntax error at line {exc.lineno}: {exc.msg}"

    root = (cfg.data_dir / "capability_staging").resolve()
    target = (root / proposal_id).resolve()
    if root not in target.parents:
        return "ERROR: invalid proposal path"
    target.mkdir(parents=True, exist_ok=True)
    manifest = {}
    for name, content in files.items():
        path = target / name
        path.write_text(content, encoding="utf-8")
        manifest[name] = {
            "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            "bytes": len(content.encode("utf-8")),
        }
    updated = db.entity_update(proposal_id, {
        "status": "awaiting_owner_review", "staged_files": manifest,
        "staged_at": _now(), "updated_at": _now(),
        "staging_path": str(target),
        "validation": "Python AST syntax parse passed; no code was executed.",
        "activation": "not installed; owner must inspect and manually integrate",
    })
    db.audit("capability.staged", f"{proposal_id}: {', '.join(files)}")
    return json.dumps(updated, indent=2)


@tool("capability_list",
      "List Capability Foundry proposals and their status. Use to resume staged work.",
      {"status": {"type": "string"}, "limit": {"type": "integer"}},
      risk="low", category="capabilities")
def capability_list(status: str = "", limit: int = 50, ctx=None) -> str:
    rows = db.entity_list(KIND, max(1, min(int(limit), 200)))
    if status:
        rows = [row for row in rows if row.get("status") == status]
    return json.dumps(rows, indent=2) if rows else "No capability proposals."


@tool("capability_inspect",
      "Inspect a capability proposal, including its staged-file hashes, syntax-check result and owner-review status.",
      {"proposal_id": {"type": "string"}}, ["proposal_id"],
      risk="low", category="capabilities")
def capability_inspect(proposal_id: str, ctx=None) -> str:
    row = _get(proposal_id)
    return json.dumps(row, indent=2) if row else f"ERROR: no capability proposal {proposal_id}"
