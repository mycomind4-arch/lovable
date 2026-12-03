"""Kimi-parity tools: paged reads, ripgrep search, glob paging, background bash,
multimodal reads and typed sub-agents.

    python tests/kimi_test.py
"""

import base64
import os
import pathlib
import socket
import sys
import tempfile
import threading
import time

import uvicorn

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

failures: list[str] = []
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def check(label: str, condition: bool, detail: str = "") -> None:
    print(("  ok   " if condition else "  FAIL ") + label + ("" if condition else f" {detail[:260]}"))
    if not condition:
        failures.append(label)


def free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def main() -> int:
    from tests.fake_provider import app as fake_app  # noqa: PLC0415

    port = free_port()
    server = uvicorn.Server(uvicorn.Config(fake_app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(60):
        if server.started:
            break
        time.sleep(0.2)

    workdir = pathlib.Path(tempfile.mkdtemp(prefix="kimi-test-"))
    os.environ.update({
        "OPENAI_API_KEY": "test-key",
        "OPENAI_BASE_URL": f"http://127.0.0.1:{port}/v1",
        "STREAM": "false",
        "MOCK_LLM": "0",
        "WORKSPACE": str(workdir),
        "DATA_DIR": str(workdir / "data"),
        "PUBLIC_DIR": str(workdir / "public"),
    })

    from app import agent, db, tools  # noqa: PLC0415 - env must be set first

    db.init_db()

    ctx = {"depth": 0, "conversation_id": "conv-k", "interactive": True}
    (workdir / "lines.txt").write_text("\n".join(f"line{i}-" + "x" * 20 for i in range(1, 61)) + "\n")

    print("paged reads")
    whole = tools.run("read_file", {"path": "lines.txt"}, ctx)
    check("whole file by default", whole.count("\n") == 59 and "line60" in whole, whole[:80])
    paged = tools.run("read_file", {"path": "lines.txt", "line_offset": 0, "n_lines": 3}, ctx)
    check("page of three", "line1" in paged and "line4" not in paged and "1-3 of 60" in paged, paged)
    tail = tools.run("read_file", {"path": "lines.txt", "line_offset": -2}, ctx)
    check("negative offset reads the tail", "line59" in tail and "line60" in tail, tail)
    capped = tools.run("read_file", {"path": "lines.txt", "max_chars": 200}, ctx)
    check("max_chars caps", "truncated at 200" in capped, capped[-80:])

    print("edits")
    (workdir / "dup.txt").write_text("same\nsame\nsame\n")
    check("ambiguous edit refused",
          tools.run("edit_file", {"path": "dup.txt", "old": "same", "new": "x"}, ctx).startswith("ERROR"))
    out = tools.run("edit_file", {"path": "dup.txt", "old": "same", "new": "x", "replace_all": True}, ctx)
    check("replace_all works", "3 occurrence" in out, out)
    check("identical strings refused",
          tools.run("edit_file", {"path": "dup.txt", "old": "x", "new": "x"}, ctx).startswith("ERROR"))

    print("search")
    (workdir / "a.py").write_text("import os\nvalue = 1\n")
    (workdir / "b.md").write_text("value = 2\nvalue = 3\n")
    files = tools.run("grep", {"pattern": "value"}, ctx)
    check("files_with_matches is the default", "a.py" in files and "b.md" in files, files)
    counts = tools.run("grep", {"pattern": "value", "output_mode": "count_matches"}, ctx)
    check("count mode counts per file", "b.md: 2" in counts, counts)
    content = tools.run("grep", {"pattern": "value = 2", "output_mode": "content", "context": 1}, ctx)
    check("content mode shows context", "b.md-1-" in content or "b.md:1:" in content, content)
    scoped = tools.run("grep", {"pattern": "value", "glob": "*.py"}, ctx)
    check("glob filter narrows", "a.py" in scoped and "b.md" not in scoped, scoped)

    print("glob paging")
    for name in ("one.txt", "two.txt", "three.txt"):
        (workdir / name).write_text(name)
        time.sleep(0.02)
    page = tools.run("find_files", {"pattern": "*.txt", "head_limit": 2}, ctx)
    check("page of two plus next offset", page.count("\n") >= 2 and "next offset 2" in page, page)
    newest = page.splitlines()[0]
    check("newest first", "three.txt" in newest, newest)

    print("background shell")
    started = tools.run("bash", {"command": "python3 -u -c \"import time;print('start');time.sleep(1);print('done')\"",
                                 "run_in_background": True, "description": "sleep demo"}, ctx)
    task_id = started.split("task ")[1].split(".")[0].strip()
    check("task id returned", bool(task_id), started)
    output = ""
    for _ in range(40):
        output = tools.run("shell_output", {"task_id": task_id}, ctx)
        if "exited" in output:
            break
        time.sleep(0.25)
    check("background task finished", "exited(0)" in output and "done" in output, output)
    check("shell_list shows it", task_id in tools.run("shell_list", {}, ctx))
    check("unknown task errors", tools.run("shell_output", {"task_id": "nope"}, ctx).startswith("ERROR"))

    print("foreground cwd")
    (workdir / "sub").mkdir(exist_ok=True)
    out = tools.run("bash", {"command": "pwd", "cwd": "sub"}, ctx)
    check("cwd honoured", "/sub" in out, out)

    print("typed sub-agents")
    messages: list[dict] = []
    agent._execute([{"id": "c1", "type": "function",
                     "function": {"name": "run_shell", "arguments": '{"command": "echo hi"}'}}],
                   0, None, lambda kind, data: None, messages, True, {"read_file"})
    check("explore agent cannot run shell", "not available to this sub-agent" in messages[-1]["content"],
          messages[-1]["content"])
    out = tools.run("task", {"subagent_type": "explore", "description": "what files are here?"}, ctx)
    check("task returns an answer", bool(out) and not out.startswith("ERROR"), out[:120])

    print("multimodal")
    (workdir / "pixel.png").write_bytes(PNG)
    out = tools.run("read_media", {"path": "pixel.png", "question": "what is this?"}, ctx)
    check("image reaches the model", "image received" in out, out)
    check("non-image refused", tools.run("read_media", {"path": "lines.txt"}, ctx).startswith("ERROR"))

    print()
    if failures:
        print(f"{len(failures)} check(s) failed: {', '.join(failures)}")
        return 1
    print("kimi parity ok")
    server.should_exit = True
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
