"""The Manus-style tool set: precise edits, persistent Python, plans, messaging,
publishing and images.

    python tests/tools_test.py
"""

import os
import pathlib
import sys
import tempfile
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    print(("  ok   " if condition else "  FAIL ") + label + ("" if condition else f" {detail[:300]}"))
    if not condition:
        failures.append(label)


def main() -> int:
    workdir = pathlib.Path(tempfile.mkdtemp(prefix="tools-test-"))
    os.environ.update({
        "MOCK_LLM": "1",
        "WORKSPACE": str(workdir / "workspace"),
        "DATA_DIR": str(workdir / "data"),
        "PUBLIC_DIR": str(workdir / "public"),
    })
    sys.path.insert(0, str(ROOT))

    from app import approvals, tools  # noqa: PLC0415 - env first

    ctx = {"depth": 0, "conversation_id": "conv-1", "interactive": True}

    print("file edits")
    tools.run("write_file", {"path": "doc.md", "content": "alpha\nbeta\ngamma\n"}, ctx)
    out = tools.run("edit_file", {"path": "doc.md", "old": "beta", "new": "BETA"}, ctx)
    check("unique replace works", "edited" in out, out)
    check("file changed", "BETA" in (pathlib.Path(os.environ["WORKSPACE"]) / "doc.md").read_text())
    check("missing text rejected",
          tools.run("edit_file", {"path": "doc.md", "old": "nope", "new": "x"}, ctx).startswith("ERROR"))
    (pathlib.Path(os.environ["WORKSPACE"]) / "dup.txt").write_text("same\nsame\n")
    check("ambiguous replace rejected",
          tools.run("edit_file", {"path": "dup.txt", "old": "same", "new": "x"}, ctx).startswith("ERROR"))
    check("append works", "appended" in tools.run("append_file", {"path": "doc.md", "content": "delta\n"}, ctx))
    check("find_files works", "doc.md" in tools.run("find_files", {"pattern": "*.md"}, ctx))

    print("python session")
    out = tools.run("python", {"code": "import math\nx = 41\nprint('set', x)"}, ctx)
    check("first run prints", "set 41" in out, out)
    out = tools.run("python", {"code": "print(x + 1, math.sqrt(9))"}, ctx)
    check("state survives between calls", "42" in out and "3.0" in out, out)
    out = tools.run("python", {"code": "raise ValueError('boom')"}, ctx)
    check("traceback comes back", "ValueError" in out, out)
    out = tools.run("python", {"code": "print('still alive')"}, ctx)
    check("session recovers", "still alive" in out, out)

    print("plan")
    out = tools.run("update_plan", {"steps": ["read the docs", "[x] set up", "ship it"]}, ctx)
    check("plan saved", "1. read the docs" in out, out)
    check("plan readable", "ship it" in tools.run("read_plan", {}, ctx))
    check("plan needs a conversation",
          tools.run("update_plan", {"steps": ["x"]}, {"depth": 0}).startswith("ERROR"))

    print("messaging")
    seen: list[dict] = []
    ctx_notify = {**ctx, "emit": lambda kind, data: seen.append({"kind": kind, **data})}
    tools.run("notify_user", {"message": "halfway there"}, ctx_notify)
    check("notice emitted", seen and seen[0]["kind"] == "notice" and "halfway" in seen[0]["message"], str(seen))

    check("unattended ask refused",
          tools.run("ask_user", {"question": "which one?"}, {"depth": 0, "conversation_id": None}).startswith("ERROR"))

    asked: list[dict] = []
    answers: dict = {}

    def asker() -> None:
        answers["value"] = tools.run(
            "ask_user", {"question": "which colour?"},
            {**ctx, "emit": lambda kind, data: asked.append(data)},
        )

    thread = threading.Thread(target=asker, daemon=True)
    thread.start()
    for _ in range(50):
        if asked:
            break
        time.sleep(0.1)
    check("question emitted", bool(asked), str(asked))
    if asked:
        approvals.answer(asked[0]["id"], "teal")
        thread.join(timeout=10)
        check("answer returned to the model", answers.get("value") == "teal", str(answers))

    print("publish")
    site = pathlib.Path(os.environ["WORKSPACE"]) / "site"
    site.mkdir(parents=True, exist_ok=True)
    (site / "index.html").write_text("<h1>published</h1>")
    out = tools.run("publish_site", {"path": "site", "slug": "demo"}, ctx)
    check("published", "/p/demo/" in out, out)
    check("files copied", (pathlib.Path(os.environ["PUBLIC_DIR"]) / "demo" / "index.html").is_file())

    print("images")
    out = tools.run("generate_image", {"prompt": "a cat"}, ctx)
    check("mock mode explains itself", out.startswith("ERROR") and "key" in out, out)

    print()
    if failures:
        print(f"{len(failures)} check(s) failed")
        return 1
    print("tools ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
