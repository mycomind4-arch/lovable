"""The agent loop: system prompt, history, tool calls, gating, verification."""

import json
import time

from . import approvals, db, llm, memory, models, permissions, slash, snapshots, tools
from . import plan as plan_store
from .config import cfg

BASE_PROMPT = """You are {name}, a personal AI agent running on {owner}own machine.

You work by taking real actions with tools, not by describing what could be done.
Today is {today}. Your workspace is {workspace} - every file path you use is
relative to it.

How to work:
- Read before you write. Inspect the actual file, record or page instead of assuming.
- Act, then verify. After a tool changes something, check the result before claiming success.
- Make several independent tool calls in one turn when they do not depend on each other.
- When a job is noisy or parallel, hand a self-contained brief to `task` or `delegate`.
- Never invent data, file contents, URLs or results. If a tool fails, say what failed and try
  a different route before giving up.
- Load a skill with `use_skill` before following its instructions.
- Save durable facts, preferences and standing instructions with `save_memory` (it updates duplicates; pass `replaces` to correct one). Use `search_memory` to recall earlier work, including past conversations.
- For anything multi-step, keep the plan current with `update_plan`.

Operating mode: {mode}
{confinement}
Answer in the user's language. Be brief and concrete: lead with the result, skip process
narration, and do not use em dashes.

{persona}
Project instructions ({agents_file}):
{agents}

Skills installed (load with use_skill):
{skills}

What you remember about the user:
{memory}"""

MODE_NOTES = {
    "auto": "everything runs without asking.",
    "ask": "high-risk tools (shell, python, deletes, schedules) wait for the user's approval.",
    "plan": "you may read and research, but every mutating tool is blocked. Produce a plan.",
}


def _agents_file_text() -> str:
    path = cfg.workspace / cfg.agents_file
    if path.is_file():
        try:
            return path.read_text()[:6000]
        except OSError:
            return "(unreadable)"
    return "(none yet; `/init` creates one)"


def _current_topic(conversation_id: str | None, topic: str | None) -> str:
    """What the user is asking about right now, used to pick relevant memories."""
    if topic:
        return topic
    if not conversation_id:
        return ""
    row = db.query_one("SELECT content FROM messages WHERE conversation_id = ? AND role = 'user' "
                       "ORDER BY rowid DESC LIMIT 1", (conversation_id,))
    return (row or {}).get("content") or ""


def _memory_block(query: str) -> str:
    rows = memory.for_prompt(query, limit=14)
    if not rows:
        return "(nothing saved yet)"
    lines = []
    for m in rows:
        tag = m["kind"] + (f"/{m['category']}" if m.get("category") else "")
        lines.append(f"- [{tag}{', pinned' if m.get('pinned') else ''}] {m['content']} (id {m['id']})")
    return "\n".join(lines)


def build_system_prompt(conversation_id: str | None = None, topic: str | None = None) -> str:
    from . import sandbox

    memory_block = _memory_block(_current_topic(conversation_id, topic))
    skills = tools._skill_index()
    skill_block = "\n".join(f"- {name}: {desc}" for name, desc in skills) or "(none)"
    current_plan = plan_store.get(conversation_id)
    plan_block = (f"\nYour current plan for this conversation:\n{current_plan}\n" if current_plan else "")
    state = sandbox.status()
    confinement = (f"Shell: {state['note']}.\n" if cfg.shell_enabled else "Shell: disabled.\n")
    owner = f"{cfg.owner_name}'s " if cfg.owner_name else "the user's "
    return BASE_PROMPT.format(
        name=cfg.agent_name,
        owner=owner,
        today=time.strftime("%A %d %B %Y, %H:%M UTC", time.gmtime()),
        workspace=cfg.workspace,
        mode=f"{cfg.mode} - {MODE_NOTES.get(cfg.mode, '')}",
        confinement=confinement,
        persona=cfg.persona,
        agents_file=cfg.agents_file,
        agents=_agents_file_text(),
        skills=skill_block,
        memory=memory_block,
    ) + plan_block


def history(conversation_id: str) -> list[dict]:
    """Rebuild provider messages from the database.

    The window keeps the NEWEST messages, not the oldest, and a compacted
    conversation starts with its stored summary.
    """
    messages: list[dict] = []
    compact = db.get_setting(f"compact:{conversation_id}")
    if compact and compact.get("summary"):
        messages.append({"role": "system",
                         "content": "Summary of the earlier part of this conversation:\n"
                                    + str(compact["summary"])})
    rows = db.list_messages(conversation_id, cfg.max_history,
                            offset=int((compact or {}).get("upto") or 0))
    for row in rows:
        role = row["role"]
        if role == "tool":
            messages.append({
                "role": "tool",
                "tool_call_id": row["tool_call_id"] or "call_0",
                "name": row["name"] or "tool",
                "content": row["content"] or "",
            })
        elif role == "assistant":
            message: dict = {"role": "assistant", "content": row["content"] or ""}
            if row["tool_calls"]:
                message["tool_calls"] = row["tool_calls"]
            messages.append(message)
        else:
            messages.append({"role": role, "content": row["content"] or ""})
    return messages


def _execute(tool_calls: list, depth: int, conversation_id: str | None, emit, messages: list[dict],
             interactive: bool = True, permitted: set[str] | None = None,
             turn: dict | None = None, should_stop=None) -> None:
    """Run each tool call, append the tool message to `messages`, persist it."""
    turn = turn if turn is not None else {}
    for call in tool_calls:
        if should_stop and should_stop():
            raise Cancelled()
        fn = call.get("function") or {}
        name = fn.get("name") or "unknown"
        raw = fn.get("arguments") or "{}"

        args: dict = {}
        result: str | None = None
        if permitted is not None and name not in permitted:
            result = f"ERROR: tool '{name}' is not available to this sub-agent."
        try:
            parsed = json.loads(raw) if raw.strip() else {}
            if not isinstance(parsed, dict):
                raise ValueError("arguments must be a JSON object")
            args = parsed
        except ValueError as exc:
            result = f"ERROR: could not parse arguments for {name}: {exc}"

        # The persistent policy is consulted first. The safety floor and `deny`
        # rules end the call here; `allow` skips the approval prompt (and is
        # what lets unattended runs use a gated tool); `ask` forces a human
        # even for a tool the risk level would have let through.
        verdict = permissions.evaluate(name, args, interactive) if result is None else None
        if verdict and verdict["action"] == "deny":
            db.audit("permission.deny", f"{name}: {verdict['reason']}")
            result = f"ERROR: permission denied for {name}: {verdict['reason']}."

        if result is None and approvals.blocked_by_plan(name):
            result = (f"ERROR: plan mode is on, so {name} is blocked. Investigate with read-only "
                      "tools, write the plan with update_plan, and tell the user to run /mode ask "
                      "or /mode auto when they want it executed.")

        policy_allows = bool(verdict and verdict["action"] == "allow")
        policy_asks = bool(verdict and verdict["action"] == "ask")
        if result is None and not policy_allows and (policy_asks or approvals.needs_approval(name)):
            allowed, denial = approvals.request(name, args, conversation_id, emit, interactive)
            if not allowed:
                result = denial

        if result is None and conversation_id and snapshots_needed(name, turn):
            _checkpoint(conversation_id, name, emit, turn)

        emit("tool_start", {"name": name, "args": args, "risk": tools.risk_of(name)})
        started = time.time()
        if result is None:
            result = tools.run(name, args, {"depth": depth, "conversation_id": conversation_id,
                                            "emit": emit, "interactive": interactive})
        emit("tool_end", {"name": name, "ms": int((time.time() - started) * 1000),
                          "result": result[:1500]})

        messages.append({
            "role": "tool",
            "tool_call_id": call.get("id") or f"call_{name}",
            "name": name,
            "content": result,
        })
        if conversation_id:
            db.add_message(conversation_id, "tool", content=result,
                           tool_call_id=call.get("id") or f"call_{name}", name=name)


def snapshots_needed(name: str, turn: dict) -> bool:
    return (cfg.snapshots_enabled and not turn.get("snapshot")
            and tools.is_mutating(name) and name != "update_plan")


def _checkpoint(conversation_id: str, tool_name: str, emit, turn: dict) -> None:
    try:
        row = snapshots.create(f"before {tool_name}", conversation_id)
        turn["snapshot"] = row["id"]
        emit("snapshot", {"id": row["id"], "label": row["label"], "files": row["files"]})
    except Exception as exc:  # noqa: BLE001 - a checkpoint failure must not stop the turn
        emit("notice", {"message": f"could not save a checkpoint: {exc}"})


def _permitted_for_mode(permitted: set[str] | None) -> set[str] | None:
    if cfg.mode != "plan":
        return permitted
    allowed = tools.read_only_names()
    return allowed if permitted is None else (permitted & allowed)


class Cancelled(Exception):
    """Raised inside a run when its owner asked it to stop."""


def _loop(messages: list[dict], depth: int, conversation_id: str | None, emit,
          interactive: bool = True, model: str | None = None,
          permitted: set[str] | None = None, should_stop=None, max_steps: int | None = None) -> str:
    turn: dict = {}
    active_model = model or models.get(conversation_id)
    permitted = _permitted_for_mode(permitted)
    step_budget = max_steps or cfg.max_steps

    for _ in range(step_budget):
        # Cooperative cancellation: checked between model calls and between tool batches,
        # so a stop request takes effect at the next safe point, never mid-write.
        if should_stop and should_stop():
            raise Cancelled()
        text, tool_calls, usage = llm.complete(
            messages,
            tools.schemas(permitted),
            on_token=lambda piece: emit("token", {"text": piece}),
            model=active_model,
        )
        if usage and (usage.get("prompt_tokens") or usage.get("completion_tokens")):
            db.add_usage(conversation_id, usage.get("model") or active_model or cfg.model,
                         llm.provider_for(active_model), usage.get("prompt_tokens", 0),
                         usage.get("completion_tokens", 0), usage.get("cost", 0))
            emit("usage", usage)

        if tool_calls:
            messages.append({"role": "assistant", "content": text or "", "tool_calls": tool_calls})
            if conversation_id:
                db.add_message(conversation_id, "assistant", content=text or "", tool_calls=tool_calls)
            _execute(tool_calls, depth, conversation_id, emit, messages, interactive, permitted, turn,
                     should_stop)
            if conversation_id:
                # The database is the single source of truth for a persisted chat.
                messages = [{"role": "system", "content": build_system_prompt(conversation_id)}] + history(conversation_id)
            continue

        if conversation_id:
            db.add_message(conversation_id, "assistant", content=text or "")
            _remember_episode(conversation_id)
        emit("final", {"text": text or ""})
        return text or ""

    note = f"Stopped after {step_budget} steps without a final answer."
    if conversation_id:
        db.add_message(conversation_id, "assistant", content=note)
    emit("final", {"text": note})
    return note


def _remember_episode(conversation_id: str) -> None:
    """Keep a one-line digest of this conversation so future chats can recall it.

    A failure here must never cost the user their answer.
    """
    try:
        memory.record_episode(conversation_id)
        memory.prune_episodes()
    except Exception as exc:  # noqa: BLE001
        db.audit("memory.episode_failed", f"{type(exc).__name__}: {exc}")


def run_agent(conversation_id: str, user_text: str, emit=lambda kind, data: None,
              interactive: bool = True, should_stop=None, max_steps: int | None = None) -> str:
    db.maybe_set_title(conversation_id, user_text)

    handled, reply = slash.handle(user_text, conversation_id)
    if handled:
        db.add_message(conversation_id, "user", content=user_text)
        db.add_message(conversation_id, "assistant", content=reply)
        emit("notice", {"message": reply})
        emit("final", {"text": reply})
        return reply

    db.add_message(conversation_id, "user", content=user_text)
    messages = [{"role": "system", "content": build_system_prompt(conversation_id)}] + history(conversation_id)
    return _loop(messages, depth=0, conversation_id=conversation_id, emit=emit, interactive=interactive,
                 should_stop=should_stop, max_steps=max_steps)


def run_task(task: str, depth: int = 1, allowed: set[str] | None = None) -> str:
    """Sub-agent run: same tools, no persistence, returns only the final text."""
    messages = [
        {"role": "system", "content": build_system_prompt(topic=task)},
        {"role": "user", "content": task},
    ]
    return _loop(messages, depth=depth, conversation_id=None, emit=lambda kind, data: None,
                 interactive=False, permitted=allowed)
