"""Model access.

Three protocols behind one function: OpenAI-compatible (OpenAI, OpenRouter,
Groq, vLLM, LM Studio, Ollama), Anthropic and Gemini. Plus retries with
backoff, token accounting, and a scripted mock model so the whole agent works
with no credentials at all.
"""

import json
import time

import requests

from . import pricing
from .config import cfg


class LLMError(Exception):
    pass


RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 529}


def provider_for(model: str | None = None) -> str:
    if cfg.provider in ("openai", "anthropic", "gemini"):
        return cfg.provider
    name = (model or cfg.model or "").lower()
    if name.startswith("claude"):
        return "anthropic"
    if name.startswith("gemini"):
        return "gemini"
    return "openai"


def _post(url: str, headers: dict, payload: dict, stream: bool):
    """POST with retries. Returns the response object."""
    last: Exception | None = None
    for attempt in range(max(cfg.llm_retries, 1)):
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=300, stream=stream)
        except requests.RequestException as exc:
            last = LLMError(f"Could not reach {url}: {exc}")
        else:
            if resp.status_code < 400:
                return resp
            detail = resp.text[:600].replace("\n", " ")
            last = LLMError(f"Provider returned {resp.status_code}: {detail}")
            if resp.status_code not in RETRY_STATUS:
                raise last
        if attempt + 1 < max(cfg.llm_retries, 1):
            time.sleep(cfg.llm_backoff ** attempt)
    raise last or LLMError("provider call failed")


def _usage(model: str, prompt_tokens: int, completion_tokens: int) -> dict:
    return {
        "model": model,
        "prompt_tokens": int(prompt_tokens or 0),
        "completion_tokens": int(completion_tokens or 0),
        "cost": pricing.cost(model, int(prompt_tokens or 0), int(completion_tokens or 0)),
    }


def complete(messages: list[dict], tools: list[dict], on_token=None,
             model: str | None = None) -> tuple[str, list, dict]:
    """Return (assistant_text, tool_calls, usage)."""
    if cfg.mock:
        text, calls = _mock(messages, on_token)
        return text, calls, _usage(model or "mock", 0, 0)
    provider = provider_for(model)
    if provider == "anthropic":
        return _anthropic(messages, tools, on_token, model)
    if provider == "gemini":
        return _gemini(messages, tools, on_token, model)
    return _openai(messages, tools, on_token, model)


# --------------------------------------------------------- openai-compatible

def _openai_headers() -> dict:
    headers = {"Content-Type": "application/json"}
    if cfg.api_key:
        headers["Authorization"] = f"Bearer {cfg.api_key}"
    return headers


def _openai_body(messages, tools, stream, model, temperature=None) -> dict:
    body: dict = {
        "model": model or cfg.model,
        "messages": messages,
        "stream": stream,
        "temperature": cfg.temperature if temperature is None else temperature,
        "max_tokens": cfg.max_output_tokens,
    }
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    if stream:
        body["stream_options"] = {"include_usage": True}
    return body


def _openai(messages, tools, on_token, model=None) -> tuple[str, list, dict]:
    if cfg.stream:
        return _openai_streamed(messages, tools, on_token, model)
    return _openai_plain(messages, tools, model)


def _openai_plain(messages, tools, model=None):
    resp = _post(f"{cfg.base_url}/chat/completions", _openai_headers(),
                 _openai_body(messages, tools, False, model), stream=False)
    try:
        payload = resp.json()
        message = payload["choices"][0]["message"]
    except (KeyError, IndexError, ValueError) as exc:
        raise LLMError(f"Unexpected provider payload: {resp.text[:400]}") from exc
    raw = payload.get("usage") or {}
    usage = _usage(model or cfg.model, raw.get("prompt_tokens", 0), raw.get("completion_tokens", 0))
    return message.get("content") or "", message.get("tool_calls") or [], usage


def _openai_streamed(messages, tools, on_token, model=None):
    text_parts: list[str] = []
    slots: dict[int, dict] = {}
    usage = _usage(model or cfg.model, 0, 0)

    resp = _post(f"{cfg.base_url}/chat/completions", _openai_headers(),
                 _openai_body(messages, tools, True, model), stream=True)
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
        if chunk.get("usage"):
            usage = _usage(model or cfg.model, chunk["usage"].get("prompt_tokens", 0),
                           chunk["usage"].get("completion_tokens", 0))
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

    return "".join(text_parts), [slots[i] for i in sorted(slots)], usage


# --------------------------------------------------------------- anthropic

def _anthropic_convert(messages: list[dict]) -> tuple[str, list[dict]]:
    system = "\n".join(m.get("content") or "" for m in messages if m.get("role") == "system").strip()
    converted: list[dict] = []
    for message in messages:
        role = message.get("role")
        if role == "system":
            continue
        if role == "tool":
            block = {
                "type": "tool_result",
                "tool_use_id": message.get("tool_call_id") or "call_0",
                "content": message.get("content") or "",
            }
            if converted and converted[-1]["role"] == "user" and isinstance(converted[-1]["content"], list):
                converted[-1]["content"].append(block)
            else:
                converted.append({"role": "user", "content": [block]})
            continue
        if role == "assistant":
            blocks: list[dict] = []
            if message.get("content"):
                blocks.append({"type": "text", "text": message["content"]})
            for call in message.get("tool_calls") or []:
                fn = call.get("function") or {}
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except ValueError:
                    args = {}
                blocks.append({"type": "tool_use", "id": call.get("id") or "call_0",
                               "name": fn.get("name") or "unknown", "input": args})
            converted.append({"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]})
            continue
        content = message.get("content")
        converted.append({"role": "user", "content": content if isinstance(content, list)
                          else [{"type": "text", "text": content or ""}]})
    return system, converted


def _anthropic_tools(tools: list[dict]) -> list[dict]:
    out = []
    for entry in tools or []:
        fn = entry.get("function") or {}
        out.append({"name": fn.get("name"), "description": fn.get("description") or "",
                    "input_schema": fn.get("parameters") or {"type": "object", "properties": {}}})
    return out


def _anthropic_headers() -> dict:
    return {
        "Content-Type": "application/json",
        "x-api-key": cfg.anthropic_key,
        "anthropic-version": "2023-06-01",
    }


def _anthropic_body(messages, tools, stream, model) -> dict:
    system, converted = _anthropic_convert(messages)
    body: dict = {
        "model": model or cfg.model,
        "messages": converted,
        "max_tokens": cfg.max_output_tokens,
        "temperature": cfg.temperature,
        "stream": stream,
    }
    if system:
        body["system"] = system
    if tools:
        body["tools"] = _anthropic_tools(tools)
    return body


def _anthropic(messages, tools, on_token, model=None):
    if not cfg.anthropic_key:
        raise LLMError("ANTHROPIC_API_KEY is not set")
    if cfg.stream:
        return _anthropic_streamed(messages, tools, on_token, model)
    resp = _post(f"{cfg.anthropic_base}/v1/messages", _anthropic_headers(),
                 _anthropic_body(messages, tools, False, model), stream=False)
    payload = resp.json()
    text_parts, calls = [], []
    for block in payload.get("content") or []:
        if block.get("type") == "text":
            text_parts.append(block.get("text") or "")
        elif block.get("type") == "tool_use":
            calls.append({"id": block.get("id"), "type": "function",
                          "function": {"name": block.get("name"),
                                       "arguments": json.dumps(block.get("input") or {})}})
    raw = payload.get("usage") or {}
    usage = _usage(model or cfg.model, raw.get("input_tokens", 0), raw.get("output_tokens", 0))
    return "".join(text_parts), calls, usage


def _anthropic_streamed(messages, tools, on_token, model=None):
    resp = _post(f"{cfg.anthropic_base}/v1/messages", _anthropic_headers(),
                 _anthropic_body(messages, tools, True, model), stream=True)
    text_parts: list[str] = []
    calls: list[dict] = []
    current: dict | None = None
    partial: list[str] = []
    prompt_tokens = completion_tokens = 0

    for raw in resp.iter_lines(decode_unicode=True):
        if not raw or not raw.startswith("data:"):
            continue
        data = raw[5:].strip()
        try:
            event = json.loads(data)
        except ValueError:
            continue
        kind = event.get("type")
        if kind == "message_start":
            prompt_tokens = ((event.get("message") or {}).get("usage") or {}).get("input_tokens", 0)
        elif kind == "content_block_start":
            block = event.get("content_block") or {}
            if block.get("type") == "tool_use":
                current = {"id": block.get("id"), "name": block.get("name")}
                partial = []
        elif kind == "content_block_delta":
            delta = event.get("delta") or {}
            if delta.get("type") == "text_delta":
                piece = delta.get("text") or ""
                if piece:
                    text_parts.append(piece)
                    if on_token:
                        on_token(piece)
            elif delta.get("type") == "input_json_delta":
                partial.append(delta.get("partial_json") or "")
        elif kind == "content_block_stop":
            if current is not None:
                try:
                    arguments = json.loads("".join(partial) or "{}")
                except ValueError:
                    arguments = {}
                calls.append({"id": current["id"], "type": "function",
                              "function": {"name": current["name"],
                                           "arguments": json.dumps(arguments)}})
                current = None
                partial = []
        elif kind == "message_delta":
            completion_tokens = ((event.get("usage") or {}).get("output_tokens")
                                 or completion_tokens)

    return "".join(text_parts), calls, _usage(model or cfg.model, prompt_tokens, completion_tokens)


# ------------------------------------------------------------------ gemini

def _gemini_convert(messages: list[dict]) -> tuple[str, list[dict]]:
    system = "\n".join(m.get("content") or "" for m in messages if m.get("role") == "system").strip()
    contents: list[dict] = []
    for message in messages:
        role = message.get("role")
        if role == "system":
            continue
        if role == "tool":
            contents.append({"role": "user", "parts": [{
                "functionResponse": {
                    "name": message.get("name") or "tool",
                    "response": {"result": message.get("content") or ""},
                }
            }]})
            continue
        if role == "assistant":
            parts: list[dict] = []
            if message.get("content"):
                parts.append({"text": message["content"]})
            for call in message.get("tool_calls") or []:
                fn = call.get("function") or {}
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except ValueError:
                    args = {}
                part = {"functionCall": {"name": fn.get("name") or "unknown", "args": args}}
                # Gemini 3 rejects a tool loop unless the thought signature the
                # model emitted is echoed back with the call.
                if call.get("thought_signature"):
                    part["thoughtSignature"] = call["thought_signature"]
                parts.append(part)
            contents.append({"role": "model", "parts": parts or [{"text": ""}]})
            continue
        content = message.get("content")
        if isinstance(content, list):
            parts = content
        else:
            parts = [{"text": content or ""}]
        contents.append({"role": "user", "parts": parts})
    return system, contents


def _gemini_body(messages, tools, model) -> dict:
    system, contents = _gemini_convert(messages)
    body: dict = {"contents": contents,
                  "generationConfig": {"temperature": cfg.temperature,
                                       "maxOutputTokens": cfg.max_output_tokens}}
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    if tools:
        declarations = []
        for entry in tools:
            fn = entry.get("function") or {}
            declarations.append({"name": fn.get("name"),
                                 "description": fn.get("description") or "",
                                 "parameters": fn.get("parameters") or {"type": "object", "properties": {}}})
        body["tools"] = [{"functionDeclarations": declarations}]
    return body


def _gemini(messages, tools, on_token, model=None):
    if not cfg.gemini_key:
        raise LLMError("GEMINI_API_KEY is not set")
    name = model or cfg.model
    stream = cfg.stream
    method = "streamGenerateContent?alt=sse" if stream else "generateContent"
    url = f"{cfg.gemini_base}/v1beta/models/{name}:{method}"
    if "?" in url:
        url += f"&key={cfg.gemini_key}"
    else:
        url += f"?key={cfg.gemini_key}"
    resp = _post(url, {"Content-Type": "application/json"}, _gemini_body(messages, tools, name), stream=stream)

    text_parts: list[str] = []
    calls: list[dict] = []
    prompt_tokens = completion_tokens = 0

    def consume(payload: dict) -> None:
        nonlocal prompt_tokens, completion_tokens
        usage = payload.get("usageMetadata") or {}
        prompt_tokens = usage.get("promptTokenCount", prompt_tokens)
        completion_tokens = usage.get("candidatesTokenCount", completion_tokens)
        for candidate in payload.get("candidates") or []:
            for part in (candidate.get("content") or {}).get("parts") or []:
                if "text" in part:
                    piece = part["text"]
                    text_parts.append(piece)
                    if on_token:
                        on_token(piece)
                elif "functionCall" in part:
                    call = part["functionCall"]
                    entry = {"id": f"call_{len(calls) + 1}", "type": "function",
                             "function": {"name": call.get("name"),
                                          "arguments": json.dumps(call.get("args") or {})}}
                    signature = part.get("thoughtSignature")
                    if signature:
                        entry["thought_signature"] = signature
                    calls.append(entry)

    if stream:
        for raw in resp.iter_lines(decode_unicode=True):
            if not raw or not raw.startswith("data:"):
                continue
            data = raw[5:].strip()
            if not data or data == "[DONE]":
                continue
            try:
                consume(json.loads(data))
            except ValueError:
                continue
    else:
        consume(resp.json())

    return "".join(text_parts), calls, _usage(name, prompt_tokens, completion_tokens)


# ------------------------------------------------------------------ mock model

_MOCK_ARGS = {
    "write": ("write_file", {"path": "mock_note.md", "content": "# written by the mock model\n"}),
    "search": ("web_search", {"query": "local ai agent frameworks", "max_results": 3}),
    "memory": ("save_memory", {"content": "The mock model ran successfully.", "kind": "fact"}),
    "entity": ("entity_create", {"kind": "Note", "data": {"text": "mock entity"}}),
    "shell": ("run_shell", {"command": "echo hi from the mock model"}),
    "time": ("current_time", {}),
    "plan": ("update_plan", {"steps": ["[x] look around", "[ ] write it up"]}),
    "snapshot": ("snapshot", {"label": "mock checkpoint"}),
    "research": ("research", {"question": "what is a local agent"}),
    "document": ("create_document", {"path": "mock.docx", "title": "Mock", "markdown": "# Hi"}),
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
        text, _, _ = _openai_plain(messages, None, None)
    except LLMError as exc:
        return f"ERROR: {exc}"
    return text or "(the model returned no description)"
