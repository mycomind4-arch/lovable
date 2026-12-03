"""A fake OpenAI-compatible provider, used to test the real provider code path
without an API key. Streams a tool call split across several deltas, which is
the part most likely to break against real providers.
"""

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI()

TOOL_CHUNKS = [
    {"id": "call_1", "index": 0, "type": "function",
     "function": {"name": "current_time", "arguments": ""}},
    {"index": 0, "function": {"arguments": "{"}},
    {"index": 0, "function": {"arguments": '"unused"'}},
    {"index": 0, "function": {"arguments": ": 1}"}},
]
TEXT_CHUNKS = ["Fake ", "provider ", "finished."]


def frame(delta: dict, finish: str | None = None) -> str:
    return "data: " + __import__("json").dumps({
        "id": "chatcmpl-fake",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }) + "\n\n"


def has_image(messages: list[dict]) -> bool:
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            if any(isinstance(part, dict) and part.get("type") == "image_url" for part in content):
                return True
    return False


@app.post("/v1/chat/completions")
async def completions(request: Request):
    body = await request.json()
    messages = body.get("messages", [])
    if has_image(messages):
        if not body.get("stream"):
            return JSONResponse({"choices": [{"message": {
                "role": "assistant", "content": "image received"}}]})
        def vision():
            yield frame({"content": "image received"})
            yield frame({}, finish="stop")
            yield "data: [DONE]\n\n"
        return StreamingResponse(vision(), media_type="text/event-stream")
    last = messages[-1] if messages else {}
    first_turn = last.get("role") == "user"

    if not body.get("stream"):
        if first_turn:
            return JSONResponse({"choices": [{"message": {
                "role": "assistant", "content": None,
                "tool_calls": [{"id": "call_1", "type": "function",
                                "function": {"name": "current_time", "arguments": '{"unused": 1}'}}],
            }}]})
        return JSONResponse({"choices": [{"message": {
            "role": "assistant", "content": "".join(TEXT_CHUNKS)}}]})

    def generate():
        if first_turn:
            for piece in TOOL_CHUNKS:
                yield frame({"tool_calls": [piece]})
            yield frame({}, finish="tool_calls")
        else:
            for piece in TEXT_CHUNKS:
                yield frame({"content": piece})
            yield frame({}, finish="stop")
        yield "data: [DONE]\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream")
