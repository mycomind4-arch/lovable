"""MCP client: expose tools from Model Context Protocol servers.

Reads `mcp.json` at the repo root (override with MCP_CONFIG) and merges each
server's tools into the registry as `mcp__<server>__<tool>`. Both transports are
supported: a stdio server launched as a subprocess, and a remote HTTP endpoint.
"""

import json
import os
import queue
import subprocess
import threading
import time

import requests

from . import tools as registry
from .config import cfg

PROTOCOL_VERSION = "2024-11-05"
_clients: dict[str, object] = {}
_stats = {"servers": 0, "tools": 0, "errors": []}


class McpError(RuntimeError):
    pass


class _Base:
    def __init__(self, name: str, spec: dict) -> None:
        self.name = name
        self.spec = spec
        self._id = 0
        self._lock = threading.Lock()

    def _next_id(self) -> int:
        self._id += 1
        return self._id

    def initialize(self) -> dict:
        result = self.rpc("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "local-superagent", "version": "1.2"},
        })
        try:
            self.notify("notifications/initialized")
        except Exception:  # noqa: BLE001 - optional per spec
            pass
        return result or {}

    def list_tools(self) -> list[dict]:
        return (self.rpc("tools/list") or {}).get("tools", [])

    def call(self, tool: str, args: dict) -> str:
        result = self.rpc("tools/call", {"name": tool, "arguments": args}, timeout=180) or {}
        text = "\n".join(
            part.get("text", "") for part in result.get("content", []) if part.get("type") == "text"
        )
        text = text or json.dumps(result, default=str)
        return f"ERROR: {text}" if result.get("isError") else text


class StdioServer(_Base):
    def __init__(self, name: str, spec: dict) -> None:
        super().__init__(name, spec)
        env = {**os.environ, **(spec.get("env") or {})}
        self.proc = subprocess.Popen(
            [spec["command"], *spec.get("args", [])],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, bufsize=1, env=env,
        )
        self._queue: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True, name=f"mcp-{name}").start()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                self._queue.put(json.loads(line))
            except ValueError:
                continue

    def _send(self, message: dict) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def rpc(self, method: str, params: dict | None = None, timeout: int = 60) -> dict | None:
        with self._lock:
            rid = self._next_id()
            message = {"jsonrpc": "2.0", "id": rid, "method": method}
            if params is not None:
                message["params"] = params
            self._send(message)
            deadline = time.time() + timeout
            while time.time() < deadline:
                try:
                    item = self._queue.get(timeout=max(0.05, deadline - time.time()))
                except queue.Empty:
                    break
                if item.get("id") == rid:
                    if "error" in item:
                        raise McpError(str(item["error"].get("message", item["error"])))
                    return item.get("result")
            raise McpError(f"{self.name}: no response to {method}")

    def notify(self, method: str) -> None:
        with self._lock:
            self._send({"jsonrpc": "2.0", "method": method})

    def close(self) -> None:
        try:
            self.proc.terminate()
        except Exception:  # noqa: BLE001
            pass


class HttpServer(_Base):
    def __init__(self, name: str, spec: dict) -> None:
        super().__init__(name, spec)
        self.url = spec["url"]
        self.headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                        **(spec.get("headers") or {})}

    def rpc(self, method: str, params: dict | None = None, timeout: int = 60) -> dict | None:
        with self._lock:
            rid = self._next_id()
            message = {"jsonrpc": "2.0", "id": rid, "method": method}
            if params is not None:
                message["params"] = params
            resp = requests.post(self.url, json=message, headers=self.headers, timeout=timeout)
            resp.raise_for_status()
            payload = resp.json()
            if "error" in payload:
                raise McpError(str(payload["error"]))
            return payload.get("result")

    def notify(self, method: str) -> None:
        with self._lock:
            requests.post(self.url, json={"jsonrpc": "2.0", "method": method}, headers=self.headers, timeout=30)

    def close(self) -> None:
        return None


def _register(server: str, client: _Base, spec: dict) -> None:
    name = f"mcp__{server}__{spec['name']}"
    schema = spec.get("inputSchema") or {"type": "object", "properties": {}}
    if "type" not in schema:
        schema = {"type": "object", "properties": schema.get("properties") or {}, "required": schema.get("required") or []}

    def call(ctx=None, _client=client, _tool=spec["name"], **kwargs):
        return _client.call(_tool, kwargs)

    registry.TOOLS[name] = {
        "fn": call,
        "schema": {
            "type": "function",
            "function": {
                "name": name,
                "description": f"[MCP {server}] {spec.get('description') or spec['name']}",
                "parameters": schema,
            },
        },
    }


def start() -> dict:
    """Connect every configured server and register its tools. Never raises."""
    global _stats
    _stats = {"servers": 0, "tools": 0, "errors": []}
    if not cfg.mcp_config.is_file():
        return _stats
    try:
        config = json.loads(cfg.mcp_config.read_text())
    except ValueError as exc:
        _stats["errors"].append(f"mcp.json is not valid JSON: {exc}")
        return _stats

    for name, spec in (config.get("servers") or {}).items():
        if spec.get("disabled"):
            continue
        try:
            client: _Base = HttpServer(name, spec) if spec.get("url") else StdioServer(name, spec)
            client.initialize()
            found = client.list_tools()
            for tool_spec in found:
                _register(name, client, tool_spec)
            _clients[name] = client
            _stats["servers"] += 1
            _stats["tools"] += len(found)
        except Exception as exc:  # noqa: BLE001 - one bad server must not stop startup
            _stats["errors"].append(f"{name}: {type(exc).__name__}: {exc}")
    return _stats


def stats() -> dict:
    return _stats


def stop() -> None:
    for client in _clients.values():
        try:
            client.close()  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass
    _clients.clear()
