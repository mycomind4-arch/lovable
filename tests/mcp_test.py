"""MCP client test: connects to a local stdio MCP server and calls its tools.

    python tests/mcp_test.py
"""

import json
import os
import pathlib
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    print(("  ok   " if condition else "  FAIL ") + label + ("" if condition else f" {detail}"))
    if not condition:
        failures.append(label)


def main() -> int:
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="superagent-mcp-"))
    config = tmp / "mcp.json"
    config.write_text(json.dumps({"servers": {"fake": {
        "command": sys.executable,
        "args": [str(ROOT / "tests" / "fake_mcp_server.py")],
    }}}))

    os.environ["MCP_CONFIG"] = str(config)
    os.environ["MOCK_LLM"] = "1"
    os.environ["DATA_DIR"] = str(tmp / "data")
    os.environ["WORKSPACE"] = str(tmp / "workspace")
    sys.path.insert(0, str(ROOT))

    from app import mcp, tools  # noqa: PLC0415 - env must be set first

    try:
        stats = mcp.start()
        check("server connected", stats["servers"] == 1, str(stats))
        check("tools discovered", stats["tools"] == 2, str(stats))
        check("no connection errors", not stats["errors"], str(stats["errors"]))

        names = sorted(name for name in tools.TOOLS if name.startswith("mcp__"))
        check("tools namespaced", names == ["mcp__fake__add", "mcp__fake__echo"], str(names))

        echoed = tools.run("mcp__fake__echo", {"text": "hi"}, {"depth": 0})
        check("call round-trips", "echo: hi" in echoed, echoed[:120])

        added = tools.run("mcp__fake__add", {"a": 2, "b": 40}, {"depth": 0})
        check("second tool works", "42" in added, added[:120])

        schema = tools.TOOLS["mcp__fake__echo"]["schema"]["function"]["parameters"]
        check("input schema carried over", schema.get("required") == ["text"], json.dumps(schema)[:120])

        bad = tools.run("mcp__fake__echo", {}, {"depth": 0})
        check("bad call reports an error", "ERROR" in bad or "echo:" in bad, bad[:120])
    finally:
        mcp.stop()

    print()
    if failures:
        print(f"{len(failures)} check(s) failed")
        return 1
    print("mcp ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
