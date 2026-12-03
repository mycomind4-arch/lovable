"""A minimal MCP server over stdio. Used by tests/mcp_test.py."""

import json
import sys

TOOLS = [
    {
        "name": "echo",
        "description": "Echo the given text back.",
        "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
    },
    {
        "name": "add",
        "description": "Add two numbers.",
        "inputSchema": {
            "type": "object",
            "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
            "required": ["a", "b"],
        },
    },
]


def respond(rid, result) -> None:
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": result}) + "\n")
    sys.stdout.flush()


for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        message = json.loads(line)
    except ValueError:
        continue
    method = message.get("method")
    rid = message.get("id")

    if method == "initialize":
        respond(rid, {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "fake-mcp", "version": "0.1"}})
    elif method == "tools/list":
        respond(rid, {"tools": TOOLS})
    elif method == "tools/call":
        params = message.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == "echo":
            respond(rid, {"content": [{"type": "text", "text": f"echo: {args.get('text', '')}"}]})
        elif name == "add":
            respond(rid, {"content": [{"type": "text", "text": str(args.get("a", 0) + args.get("b", 0))}]})
        else:
            respond(rid, {"content": [{"type": "text", "text": f"unknown tool {name}"}], "isError": True})
    elif method and method.startswith("notifications/"):
        continue
    elif rid is not None:
        respond(rid, {})
