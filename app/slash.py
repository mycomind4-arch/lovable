"""Slash commands: cheap, deterministic actions that never cost a model call.

    /help  /tools  /cost  /plan  /snapshot  /rewind  /mode  /model  /init
    /compact  /files  /status
"""

import os

from . import db, snapshots, tools
from .config import MODES, cfg


def _tools_list() -> str:
    groups: dict[str, list[str]] = {}
    for entry in tools.catalogue():
        groups.setdefault(entry["category"], []).append(f"{entry['name']}({entry['risk'][0]})")
    return "\n".join(f"{category}: {', '.join(sorted(names))}" for category, names in sorted(groups.items()))


def _init_agents_file() -> str:
    target = cfg.workspace / cfg.agents_file
    if target.is_file():
        return f"{cfg.agents_file} already exists at the workspace root; edit it to change the agent's standing instructions."
    listing = []
    for name in sorted(os.listdir(cfg.workspace))[:40]:
        path = cfg.workspace / name
        listing.append(f"- {name}{'/' if path.is_dir() else ''}")
    body = (
        f"# {cfg.agents_file}\n\n"
        "Standing instructions for the agent in this workspace. Everything here is loaded into "
        "the system prompt on every turn.\n\n"
        "## Project\n\n"
        "- Describe what this workspace is for.\n"
        "- Note the commands that build, test and run it.\n\n"
        "## Conventions\n\n"
        "- Match the existing style.\n"
        "- Run the tests before claiming a change works.\n\n"
        "## Files here now\n\n" + ("\n".join(listing) or "- (empty)") + "\n"
    )
    target.write_text(body)
    return f"created {cfg.agents_file} with the workspace inventory; fill in the project notes."


def _compact(conversation_id: str) -> str:
    from . import llm

    messages = db.list_messages(conversation_id)
    if len(messages) < 12:
        return "nothing to compact yet: this conversation is still short."
    keep = 8
    older = messages[:-keep]
    transcript = "\n".join(
        f"{m['role']}: {(m['content'] or '')[:400]}" for m in older if m["role"] in ("user", "assistant")
    )[:24000]
    if cfg.mock:
        summary = f"{len(older)} earlier messages were summarised (mock mode, no model call)."
    else:
        try:
            summary, _, _ = llm.complete(
                [{"role": "system", "content": "Summarise this conversation for your own future context. "
                                               "Keep decisions, facts, file paths and open questions. Be terse."},
                 {"role": "user", "content": transcript}],
                [],
            )
        except llm.LLMError as exc:
            return f"ERROR: could not summarise: {exc}"
    db.set_setting(f"compact:{conversation_id}", {"summary": summary.strip()[:4000],
                                                  "upto": len(older)})
    db.audit("conversation.compact", f"{conversation_id}: {len(older)} messages")
    return (f"compacted {len(older)} messages into a summary. The last {keep} stay verbatim, "
            "and the transcript is untouched in the database.")


def handle(text: str, conversation_id: str | None) -> tuple[bool, str]:
    """Return (handled, reply)."""
    stripped = (text or "").strip()
    if not stripped.startswith("/"):
        return False, ""
    command, _, argument = stripped.partition(" ")
    command = command.lower()
    argument = argument.strip()

    if command in ("/help", "/?"):
        return True, (
            "Commands: /tools, /cost, /plan, /snapshot [label], /rewind [id], /files, /status, "
            "/mode auto|ask|plan, /model <name>, /init, /compact. Anything else is a normal message."
        )
    if command == "/tools":
        return True, _tools_list()
    if command == "/cost":
        summary = db.usage_summary()
        return True, (f"{summary['calls']} model calls, {summary['prompt_tokens']} prompt + "
                      f"{summary['completion_tokens']} completion tokens, about ${summary['cost']:.4f} "
                      f"(${summary['today_cost']:.4f} today).")
    if command == "/plan":
        from . import plan as plan_store
        return True, plan_store.get(conversation_id) or "no plan yet"
    if command == "/files":
        return True, tools.run("list_files", {"path": argument or "."}, {})
    if command == "/snapshot":
        row = snapshots.create(argument or "manual checkpoint", conversation_id)
        return True, f"checkpoint {row['id']} saved ({row['files']} files, {row['bytes']} bytes)."
    if command == "/rewind":
        rows = snapshots.list_snapshots(limit=20, conversation_id=conversation_id)
        if not rows:
            return True, "no checkpoints for this conversation yet."
        target = argument or rows[0]["id"]
        match = next((row for row in rows if row["id"] == target), None)
        if not match:
            return True, f"no checkpoint '{target}'. Recent: " + ", ".join(r["id"] for r in rows[:5])
        snapshots.restore(match["id"])
        return True, f"workspace restored to checkpoint {match['id']} ({match['label']})."
    if command == "/mode":
        if argument not in MODES:
            return True, f"mode is {cfg.mode}. Use /mode {'|'.join(MODES)}."
        db.set_setting("mode", argument)
        cfg.mode = argument
        return True, f"mode set to {argument}."
    if command == "/model":
        from . import models
        if not argument:
            return True, "models: " + ", ".join(models.options())
        if not conversation_id:
            return True, "open a conversation first."
        try:
            chosen = models.set_model(conversation_id, argument)
        except ValueError as exc:
            return True, f"ERROR: {exc}"
        return True, f"model for this conversation is now {chosen}."
    if command == "/init":
        return True, _init_agents_file()
    if command == "/compact":
        if not conversation_id:
            return True, "open a conversation first."
        return True, _compact(conversation_id)
    if command == "/status":
        from . import sandbox
        state = sandbox.status()
        return True, (f"mode={cfg.mode} model={cfg.model} provider={cfg.provider} "
                      f"tools={len(tools.TOOLS)} shell={'on' if cfg.shell_enabled else 'off'} "
                      f"confinement={state['mode']} auth={'on' if cfg.auth_required else 'off'}")
    return False, ""
