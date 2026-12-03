"""Persistent permission policy: what the agent may do without asking, what
needs a human, and what it must never do.

A rule is (tool glob, optional argument regex, action). Actions:

    allow  run without asking, even in an unattended run
    ask    wait for a human (the existing approval flow)
    deny   refuse outright

Resolution, in order:

 1. The hard floor. A short list of catastrophic patterns is always denied and
    no rule, mode or approval can lift it.
 2. Matching rules. `deny` beats `ask` beats `allow`. Within one action the
    most specific rule wins (longer argument pattern, then more literal tool
    name, then higher priority), so "allow bash: ^git status" coexists with
    "ask bash".
 3. No rule matched: fall back to the risk-and-mode behaviour in `approvals`,
    so an install with an empty policy behaves exactly as it did before.

Scopes. A rule may name a `scope`: "global" applies everywhere, "unattended"
only to runs with no human watching (scheduler, background jobs, webhooks),
"interactive" only to chat. This is what lets a nightly job run `git pull`
unattended while the same command in chat still asks.
"""

import fnmatch
import json
import re
import threading

from . import db
from .config import cfg

ACTIONS = ("allow", "ask", "deny")
SCOPES = ("global", "interactive", "unattended")
_RANK = {"deny": 3, "ask": 2, "allow": 1}

SCHEMA = """
CREATE TABLE IF NOT EXISTS permission_rules (
  id TEXT PRIMARY KEY,
  tool TEXT NOT NULL,
  match TEXT NOT NULL DEFAULT '',
  action TEXT NOT NULL,
  scope TEXT NOT NULL DEFAULT 'global',
  priority INTEGER NOT NULL DEFAULT 0,
  note TEXT NOT NULL DEFAULT '',
  hits INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
)
"""

# Catastrophic or irreversible patterns. Checked against the flattened
# arguments of any tool, before any rule. These are a floor, not a policy.
HARD_DENY: list[tuple[str, re.Pattern]] = [
    ("recursive delete of the filesystem root or home",
     re.compile(r"\brm\s+(-[a-zA-Z]*[rf][a-zA-Z]*\s+)+(/|~|\$HOME|/\*|~/\*)(\s|$)")),
    ("fork bomb", re.compile(r":\(\)\s*\{.*:\s*\|\s*:.*\}")),
    ("piping a download into a shell",
     re.compile(r"(curl|wget)[^|;]*\|\s*(sudo\s+)?(ba|z|da)?sh\b")),
    ("writing to a block device", re.compile(r"\b(dd\b.*\bof=/dev/|mkfs(\.\w+)?\s|>\s*/dev/sd)")),
    ("force push to a protected branch",
     re.compile(r"git\s+push\b[^\n;|&]*(--force\b|\s-f\b|--force-with-lease)[^\n;|&]*\b(main|master|prod|production)\b"
                r"|git\s+push\b[^\n;|&]*\b(main|master|prod|production)\b[^\n;|&]*(--force\b|\s-f\b)")),
    ("shutting down the machine", re.compile(r"\b(shutdown|poweroff|halt)\b|\breboot\b")),
    ("changing permissions on the filesystem root", re.compile(r"\bchmod\s+(-R\s+)?[0-7]{3,4}\s+/(\s|$)")),
]

_lock = threading.Lock()
_ensured = False


def _ensure() -> None:
    global _ensured
    with _lock:
        if not _ensured:
            db.execute(SCHEMA)
            _ensured = True


def reset_cache() -> None:
    """Tests use a fresh database; let the table be created again."""
    global _ensured
    with _lock:
        _ensured = False


# ------------------------------------------------------------------ helpers

def flatten_args(args: dict | None) -> str:
    """One searchable string out of a tool's arguments.

    `command` and `path`-like arguments come first so a rule written against
    "^git status" matches the command rather than a JSON blob.
    """
    if not args:
        return ""
    ordered = []
    for key in ("command", "cmd", "code", "path", "url", "repo", "name", "action"):
        if key in args and isinstance(args[key], (str, int, float)):
            ordered.append(str(args[key]))
    for key, value in args.items():
        if key in ("command", "cmd", "code", "path", "url", "repo", "name", "action"):
            continue
        if isinstance(value, (str, int, float, bool)):
            ordered.append(f"{key}={value}")
        else:
            ordered.append(f"{key}={json.dumps(value, default=str)[:300]}")
    return "\n".join(ordered)


def _compile(pattern: str) -> re.Pattern | None:
    if not pattern:
        return None
    try:
        return re.compile(pattern, re.IGNORECASE | re.MULTILINE)
    except re.error:
        return None


def validate(tool: str, match: str, action: str, scope: str) -> str | None:
    """Return an error message, or None when the rule is acceptable."""
    if not (tool or "").strip():
        return "tool is required (a name or a glob such as 'github_*')"
    if action not in ACTIONS:
        return f"action must be one of {', '.join(ACTIONS)}"
    if scope not in SCOPES:
        return f"scope must be one of {', '.join(SCOPES)}"
    if match:
        try:
            re.compile(match)
        except re.error as exc:
            return f"match is not a valid regular expression: {exc}"
        if len(match) > 300:
            return "match is too long (300 characters at most)"
    return None


# -------------------------------------------------------------------- rules

def add_rule(tool: str, action: str, match: str = "", scope: str = "global",
             priority: int = 0, note: str = "") -> dict:
    _ensure()
    tool, match = (tool or "").strip(), (match or "").strip()
    problem = validate(tool, match, action, scope)
    if problem:
        raise ValueError(problem)
    existing = db.query_one(
        "SELECT * FROM permission_rules WHERE tool = ? AND match = ? AND scope = ?",
        (tool, match, scope))
    if existing:
        db.execute("UPDATE permission_rules SET action = ?, priority = ?, note = ? WHERE id = ?",
                   (action, int(priority), note, existing["id"]))
        rid = existing["id"]
    else:
        rid = db.uid()
        db.execute("INSERT INTO permission_rules (id, tool, match, action, scope, priority, note, created_at) "
                   "VALUES (?,?,?,?,?,?,?,?)",
                   (rid, tool, match, action, scope, int(priority), note, db.now()))
    db.audit("permission.rule", f"{action} {tool} {match!r} scope={scope}")
    return get_rule(rid)  # type: ignore[return-value]


def get_rule(rid: str) -> dict | None:
    _ensure()
    return db.query_one("SELECT * FROM permission_rules WHERE id = ?", (rid,))


def list_rules() -> list[dict]:
    _ensure()
    return db.query("SELECT * FROM permission_rules ORDER BY created_at ASC")


def remove_rule(rid: str) -> bool:
    _ensure()
    row = get_rule(rid)
    if not row:
        return False
    db.execute("DELETE FROM permission_rules WHERE id = ?", (rid,))
    db.audit("permission.rule.remove", f"{row['action']} {row['tool']} {row['match']!r}")
    return True


# ----------------------------------------------------------------- decision

def hard_deny(tool: str, args: dict | None) -> str | None:
    """Reason string when the call hits the non-negotiable floor."""
    text = flatten_args(args)
    if not text:
        return None
    for reason, pattern in HARD_DENY:
        if pattern.search(text):
            return reason
    return None


def _specificity(rule: dict) -> tuple:
    literal = len(rule["tool"].replace("*", "").replace("?", ""))
    return (len(rule["match"] or ""), literal, int(rule["priority"]))


def evaluate(tool: str, args: dict | None, interactive: bool = True) -> dict:
    """Decide one tool call.

    Returns {"action": "allow"|"ask"|"deny"|"default", "reason": str,
    "rule": rule-or-None, "floor": bool}. "default" means no rule applied and
    the caller should fall back to the risk-based behaviour.
    """
    floor = hard_deny(tool, args)
    if floor:
        return {"action": "deny", "reason": f"blocked by the safety floor: {floor}",
                "rule": None, "floor": True}

    text = flatten_args(args)
    current = "interactive" if interactive else "unattended"
    candidates = []
    for rule in list_rules():
        if rule["scope"] not in ("global", current):
            continue
        if not fnmatch.fnmatchcase(tool, rule["tool"]):
            continue
        if rule["match"]:
            pattern = _compile(rule["match"])
            if pattern is None or not pattern.search(text):
                continue
        candidates.append(rule)

    if not candidates:
        return {"action": "default", "reason": "no rule applies", "rule": None, "floor": False}

    top = max(_RANK[rule["action"]] for rule in candidates)
    pool = [rule for rule in candidates if _RANK[rule["action"]] == top]
    winner = max(pool, key=_specificity)
    db.execute("UPDATE permission_rules SET hits = hits + 1 WHERE id = ?", (winner["id"],))
    label = f"{winner['action']} {winner['tool']}" + (f" /{winner['match']}/" if winner["match"] else "")
    return {"action": winner["action"], "reason": f"policy rule: {label}"
            + (f" ({winner['note']})" if winner["note"] else ""),
            "rule": winner, "floor": False}


def explain(tool: str, args: dict | None = None, interactive: bool = True) -> dict:
    """Dry run for the UI and the `check_permission` tool. Never records a hit."""
    from . import approvals

    floor = hard_deny(tool, args)
    if floor:
        return {"tool": tool, "decision": "deny", "because": f"safety floor: {floor}"}
    text = flatten_args(args)
    current = "interactive" if interactive else "unattended"
    matches = []
    for rule in list_rules():
        if rule["scope"] not in ("global", current):
            continue
        if not fnmatch.fnmatchcase(tool, rule["tool"]):
            continue
        if rule["match"]:
            pattern = _compile(rule["match"])
            if pattern is None or not pattern.search(text):
                continue
        matches.append(rule)
    if matches:
        top = max(_RANK[rule["action"]] for rule in matches)
        winner = max([r for r in matches if _RANK[r["action"]] == top], key=_specificity)
        return {"tool": tool, "decision": winner["action"],
                "because": f"rule {winner['id']}: {winner['action']} {winner['tool']} {winner['match']!r}"}
    from . import tools
    if approvals.blocked_by_plan(tool):
        return {"tool": tool, "decision": "deny", "because": "plan mode blocks mutating tools"}
    needs = approvals.needs_approval(tool)
    return {"tool": tool, "decision": "ask" if needs else "allow",
            "because": f"default: risk={tools.risk_of(tool)}, mode={cfg.mode}"}


# ------------------------------------------------------------------- presets

PRESETS: dict[str, list[dict]] = {
    "developer": [
        {"tool": "bash", "match": r"^\s*(git\s+(status|diff|log|show|branch|fetch)|ls|pwd|cat|head|tail|wc|grep|rg|find)\b",
         "action": "allow", "note": "read-only inspection"},
        {"tool": "bash", "match": r"^\s*(npm|pnpm|yarn|pytest|python\s+-m\s+pytest|ruff|make)\s+(test|run|check|lint|build)",
         "action": "allow", "note": "build and test"},
        {"tool": "bash", "match": r"\b(git\s+push|git\s+reset\s+--hard|git\s+clean|rm\s+-r)", "action": "ask",
         "note": "destructive or outward-facing"},
        # Reads only. A broad `github_*` allow would also cover commits and merges, so the read
        # tools are named by family and everything that writes keeps its normal behaviour.
        {"tool": "github_list_*", "action": "allow", "scope": "unattended", "note": "GitHub reads"},
        {"tool": "github_get_*", "action": "allow", "scope": "unattended", "note": "GitHub reads"},
        {"tool": "github_read_file", "action": "allow", "scope": "unattended", "note": "GitHub reads"},
        {"tool": "github_repo_info", "action": "allow", "scope": "unattended", "note": "GitHub reads"},
        {"tool": "github_search_code", "action": "allow", "scope": "unattended", "note": "GitHub reads"},
        {"tool": "github_pull_diff", "action": "allow", "scope": "unattended", "note": "GitHub reads"},
        {"tool": "github_ci_status", "action": "allow", "scope": "unattended", "note": "GitHub reads"},
    ],
    "locked": [
        {"tool": "*", "action": "ask", "note": "ask for everything", "priority": -10},
    ],
}


def apply_preset(name: str) -> list[dict]:
    if name not in PRESETS:
        raise ValueError(f"unknown preset {name!r}; choose from {', '.join(PRESETS)}")
    return [add_rule(**rule) for rule in PRESETS[name]]


def summary() -> dict:
    rules = list_rules()
    counts = {action: sum(1 for rule in rules if rule["action"] == action) for action in ACTIONS}
    return {"rules": len(rules), "by_action": counts, "floor": [reason for reason, _ in HARD_DENY]}
