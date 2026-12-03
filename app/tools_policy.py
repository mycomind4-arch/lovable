"""Tools for reading the permission policy, and for proposing a change to it.

The agent can see what it is allowed to do and can dry-run a call before
making it. It cannot loosen its own policy: adding or removing a rule is
`high` risk, so it always waits for a human, and an unattended run can never
change the rules that govern it.
"""

import json

from . import permissions
from .tools import tool


@tool("check_permission",
      "Dry-run the permission policy: would this tool call be allowed, need approval, or be denied? "
      "Use it before a risky step so you can ask the user first instead of failing mid-task.",
      {"tool": {"type": "string"},
       "args": {"type": "object", "description": "The arguments you plan to pass."},
       "unattended": {"type": "boolean", "description": "Check as a scheduled or background run."}},
      ["tool"], risk="low", category="permissions")
def check_permission(tool: str, args: dict | None = None, unattended: bool = False, ctx=None) -> str:  # noqa: A002
    return json.dumps(permissions.explain(tool, args or {}, interactive=not unattended), indent=2)


@tool("list_permissions", "List the permission rules and the always-on safety floor.", {},
      risk="low", category="permissions")
def list_permissions(ctx=None) -> str:
    rules = permissions.list_rules()
    lines = [f"{r['id']}  {r['action']:<5} {r['tool']}"
             + (f"  /{r['match']}/" if r["match"] else "")
             + f"  scope={r['scope']} hits={r['hits']}" + (f"  # {r['note']}" if r["note"] else "")
             for r in rules]
    body = "\n".join(lines) or "(no rules: risk level and mode decide)"
    floor = "\n".join(f"- {reason}" for reason in permissions.summary()["floor"])
    return f"Rules:\n{body}\n\nAlways denied (cannot be overridden):\n{floor}"


@tool("set_permission",
      "Add or update a permission rule. Always needs the user's approval. action is allow, ask or deny; "
      "match is an optional regex tested against the call's arguments.",
      {"tool": {"type": "string", "description": "Tool name or glob, e.g. 'bash' or 'github_*'."},
       "action": {"type": "string", "enum": ["allow", "ask", "deny"]},
       "match": {"type": "string", "description": "Optional regex over the arguments."},
       "scope": {"type": "string", "enum": ["global", "interactive", "unattended"]},
       "note": {"type": "string"}},
      ["tool", "action"], risk="high", category="permissions")
def set_permission(tool: str, action: str, match: str = "", scope: str = "global",
                   note: str = "", ctx=None) -> str:  # noqa: A002
    try:
        row = permissions.add_rule(tool, action, match, scope, note=note)
    except ValueError as exc:
        return f"ERROR: {exc}"
    return f"rule {row['id']}: {row['action']} {row['tool']} {row['match']!r} scope={row['scope']}"


@tool("remove_permission", "Remove a permission rule by id. Always needs the user's approval.",
      {"id": {"type": "string"}}, ["id"], risk="high", category="permissions")
def remove_permission(id: str, ctx=None) -> str:  # noqa: A002
    return f"removed {id}" if permissions.remove_rule(id) else f"ERROR: no rule {id}"
