"""The agent loop: system prompt, history, tool calls, verification."""

import json
import time

from . import approvals, db, llm, models, plan as plan_store, tools
from .config import cfg

BASE_PROMPT = """You are {name}, a personal AI agent running on {owner}own machine.

You work by taking real actions with tools, not by describing what could be done.
Today is {today}. Your workspace is {workspace} - every file path you use is
relative to it.

How to work:
- Read before you write. Inspect the actual file, record or page instead of assuming.
- Act, then verify. After a tool changes something, check the result before claiming success.
- Make several independent tool calls in one turn when they do not depend on each other.
- When a job is noisy or parallel, hand a self-contained brief to `delegate` and use its answer.
- Never invent data, file contents, URLs or results. If a tool fails, say what failed and try
  a different route before giving up.
- Load a skill with `use_skill` before following its instructions.
- Save durable facts and preferences about the user with `save_memory`.

Answer in the user's language. Be brief and concrete: lead with the result, skip process
narration, and do not use em dashes.

{persona}
Skills installed (load with use_skill):
{skills}

What you remember about the user:
{memory}"""


def build_system_prompt(conversation_id: str | None = None) -> str:
    memories = db.list_memories(40)
    memory_block = "\n".join(f"- [{m['kind']}] {m['content']}" for m in memories) or "(nothing saved yet)"
    skills = tools._skill_index()
    skill_block = "\n".join(f"- {name}: {desc}" for name, desc in skills) or "(none)"
    current_plan = plan_store.get(conversation_id)
    plan_block = (f"\nYour current plan for this conversation:\n{current_plan}\n" if current_plan else "")
    owner = f"{cfg.owner_name}'s " if cfg.owner_name else "the user's "
    return BASE_PROMPT.format(
        name=cfg.agent_name,
        owner=owner,
        today=time.strftime("%A %d %B %Y, %H:%M UTC", time.gmtime()),
        workspace=cfg.workspace,
        persona=cfg.persona,
        skills=skill_block,
        memory=memory_block,
    ) + plan_block


def history(conversation_id: str) -> list[dict]:
    """Rebuild provider messages from the database."""
    messages: list[dict] = []
    for row in db.list_messages(conversation_id, cfg.max_history):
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
             interactive: bool = True, permitted: set[str] | None = None) -> None:
    """Run each tool call, append the tool message to `messages`, persist it."""
    for call in tool_calls:
        fn = call.get("function") or {}
        name = fn.get("name") or "unknown"
        raw = fn.get("arguments") or "{}"

        args: dict = {}
        result: str | None = None
        if permitted is not None and name not in permitted:
            result = "ERROR: tool '%s' is not available to this sub-agent." % name
        try:
            parsed = json.loads(raw) if raw.strip() else {}
            if not isinstance(parsed, dict):
                raise ValueError("arguments must be a JSON object")
            args = parsed
        except ValueError as exc:
            result = f"ERROR: could not parse arguments for {name}: {exc}"

        allowed = True
        if result is None and approvals.needs_approval(name):
            allowed, denial = approvals.request(name, args, conversation_id, emit, interactive)
            if not allowed:
                result = denial

        emit("tool_start", {"name": name, "args": args})
        started = time.time()
        if result is None and allowed:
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


def _loop(messages: list[dict], depth: int, conversation_id: str | None, emit,
          interactive: bool = True, model: str | None = None,
          permitted: set[str] | None = None) -> str:
    for _ in range(cfg.max_steps):
        text, tool_calls = llm.complete(
            messages,
            tools.schemas(permitted),
            on_token=lambda piece: emit("token", {"text": piece}),
            model=model,
        )

        if tool_calls:
            messages.append({"role": "assistant", "content": text or "", "tool_calls": tool_calls})
            if conversation_id:
                db.add_message(conversation_id, "assistant", content=text or "", tool_calls=tool_calls)
            _execute(tool_calls, depth, conversation_id, emit, messages, interactive, permitted)
            if conversation_id:
                # The database is the single source of truth for a persisted chat.
                messages = [{"role": "system", "content": build_system_prompt(conversation_id)}] + history(conversation_id)
            continue

        if conversation_id:
            db.add_message(conversation_id, "assistant", content=text or "")
        emit("final", {"text": text or ""})
        return text or ""

    note = f"Stopped after {cfg.max_steps} steps without a final answer."
    if conversation_id:
        db.add_message(conversation_id, "assistant", content=note)
    emit("final", {"text": note})
    return note


def run_agent(conversation_id: str, user_text: str, emit=lambda kind, data: None,
              interactive: bool = True) -> str:
    db.maybe_set_title(conversation_id, user_text)
    db.add_message(conversation_id, "user", content=user_text)
    messages = [{"role": "system", "content": build_system_prompt(conversation_id)}] + history(conversation_id)
    return _loop(messages, depth=0, conversation_id=conversation_id, emit=emit, interactive=interactive,
                 model=models.get(conversation_id))


def run_task(task: str, depth: int = 1, allowed: set[str] | None = None) -> str:
    """Sub-agent run: same tools, no persistence, returns only the final text."""
    messages = [
        {"role": "system", "content": build_system_prompt()},
        {"role": "user", "content": task},
    ]
    return _loop(messages, depth=depth, conversation_id=None, emit=lambda kind, data: None,
                 interactive=False, permitted=allowed)
