"""Model access: any OpenAI-compatible /chat/completions endpoint, plus a
scripted mock model so the whole agent works with no credentials."""

import json

import requests

from .config import cfg


class LLMError(Exception):
    pass


def _headers() -> dict:
    headers = {"Content-Type": "application/json"}
    if cfg.api_key:
        headers["Authorization"] = f"Bearer {cfg.api_key}"
    return headers


def _body(messages: list[dict], tools: list[dict], stream: bool, model: str | None = None) -> dict:
    body: dict = {"model": model or cfg.model, "messages": messages, "stream": stream}
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    return body


def _post(messages, tools, stream, model=None):
    try:
        resp = requests.post(
            f"{cfg.base_url}/chat/completions",
            headers=_headers(),
            json=_body(messages, tools, stream, model),
            timeout=300,
            stream=stream,
        )
    except requests.RequestException as exc:
        raise LLMError(f"Could not reach {cfg.base_url}: {exc}") from exc

    if resp.status_code >= 400:
        detail = resp.text[:600].replace("\n", " ")
        raise LLMError(f"Provider returned {resp.status_code}: {detail}")
    return resp


def _plain(messages, tools, model=None) -> tuple[str, list]:
    resp = _post(messages, tools, stream=False, model=model)
    try:
        message = resp.json()["choices"][0]["message"]
    except (KeyError, IndexError, ValueError) as exc:
        raise LLMError(f"Unexpected provider payload: {resp.text[:400]}") from exc
    return message.get("content") or "", message.get("tool_calls") or []


def _streamed(messages, tools, on_token, model=None) -> tuple[str, list]:
    """Accumulate content deltas and tool-call deltas from an SSE stream."""
    text_parts: list[str] = []
    slots: dict[int, dict] = {}

    resp = _post(messages, tools, stream=True, model=model)
    for raw in resp.iter_lines(decode_unicode=True):
        if not raw or not raw.startswith("data:"):
            continue
        data = raw[5:].strip()
        if data == "[DONE]":
            break
        try:
            chunk = json.loads(data)
        except ValueError:
            continue
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            piece = delta.get("content")
            if piece:
                text_parts.append(piece)
                if on_token:
                    on_token(piece)
            for call in delta.get("tool_calls") or []:
                index = call.get("index", 0)
                slot = slots.setdefault(
                    index, {"id": "", "type": "function",
                            "function": {"name": "", "arguments": ""}}
                )
                if call.get("id"):
                    slot["id"] = call["id"]
                fn = call.get("function") or {}
                if fn.get("name"):
                    slot["function"]["name"] = fn["name"]
                if fn.get("arguments"):
                    slot["function"]["arguments"] += fn["arguments"]

    return "".join(text_parts), [slots[i] for i in sorted(slots)]


def complete(messages: list[dict], tools: list[dict], on_token=None,
             model: str | None = None) -> tuple[str, list]:
    """Return (assistant_text, tool_calls) for the given model (default: cfg.model)."""
    if cfg.mock:
        return _mock(messages, on_token)
    if cfg.stream:
        return _streamed(messages, tools, on_token, model=model)
    return _plain(messages, tools, model=model)


# ------------------------------------------------------------------ mock model

_MOCK_ARGS = {
    "write": ("write_file", {"path": "mock_note.md", "content": "# written by the mock model\n"}),
    "search": ("web_search", {"query": "local ai agent frameworks", "max_results": 3}),
    "memory": ("save_memory", {"content": "The mock model ran successfully.", "kind": "fact"}),
    "entity": ("entity_create", {"kind": "Note", "data": {"text": "mock entity"}}),
    "shell": ("run_shell", {"command": "echo hi from the mock model"}),
    "time": ("current_time", {}),
}


def _mock(messages: list[dict], on_token=None) -> tuple[str, list]:
    """Scripted model: one tool call on a user turn, then a summary."""
    last = messages[-1]
    if last.get("role") == "user":
        lowered = (last.get("content") or "").lower()
        name, args = ("list_files", {"path": "."})
        for needle, pair in _MOCK_ARGS.items():
            if needle in lowered:
                name, args = pair
                break
        return "", [{
            "id": "call_mock_1",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        }]

    used = sorted({m.get("name") or "?" for m in messages if m.get("role") == "tool"})
    out = f"Mock model: the loop ran and executed {', '.join(used)}."
    if on_token:
        for i in range(0, len(out), 18):
            on_token(out[i:i + 18])
    return out, []


def describe_image(data_url: str, question: str) -> str:
    """Send one image plus a question to the model (multimodal input)."""
    if cfg.mock:
        return "ERROR: reading images needs a real provider key; this run is mocked."
    messages = [{
        "role": "user",
        "content": [
            {"type": "text", "text": question},
            {"type": "image_url", "image_url": {"url": data_url}},
        ],
    }]
    try:
        text, _ = _plain(messages, None)
    except LLMError as exc:
        return f"ERROR: {exc}"
    return text or "(the model returned no description)"
