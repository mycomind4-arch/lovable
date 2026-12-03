"""Browser tools against a local page. Needs Chromium: `python -m playwright install chromium`.

    python tests/browser_test.py
"""

import http.server
import os
import pathlib
import socketserver
import sys
import tempfile
import threading

ROOT = pathlib.Path(__file__).resolve().parent.parent
PORT = 0  # bind a free port, never collide
failures: list[str] = []

INDEX = """<!doctype html><html><head><title>Agent Test</title></head><body>
<h1 id="title">Welcome</h1>
<button onclick="document.getElementById('title').textContent='Clicked!'">Click me</button>
<input id="name" placeholder="your name" />
<a href="/second.html">Go to second page</a>
</body></html>"""

SECOND = """<!doctype html><html><head><title>Second</title></head><body>
<h1 id="s">Second page</h1></body></html>"""


def check(label: str, condition: bool, detail: str = "") -> None:
    print(("  ok   " if condition else "  FAIL ") + label + ("" if condition else f" {detail[:300]}"))
    if not condition:
        failures.append(label)


def main() -> int:
    site = pathlib.Path(tempfile.mkdtemp(prefix="browser-site-"))
    (site / "index.html").write_text(INDEX)
    (site / "second.html").write_text(SECOND)

    handler = lambda *a, **kw: http.server.SimpleHTTPRequestHandler(*a, directory=str(site), **kw)  # noqa: E731
    socketserver.TCPServer.allow_reuse_address = True
    httpd = socketserver.TCPServer(("127.0.0.1", PORT), handler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    workdir = pathlib.Path(tempfile.mkdtemp(prefix="browser-work-"))
    os.environ["MOCK_LLM"] = "1"
    os.environ["WORKSPACE"] = str(workdir)
    os.environ["DATA_DIR"] = str(workdir / "data")
    sys.path.insert(0, str(ROOT))

    from app import tools  # noqa: PLC0415 - env first

    try:
        out = tools.run("browser_navigate", {"url": f"http://127.0.0.1:{port}/"}, {})
        if "ERROR" in out[:20] and "playwright" in out:
            print("skipped: chromium is not installed")
            return 0
        check("page opened", "Welcome" in out, out)
        check("elements listed", "Click me" in out and "[1]" in out, out)

        out = tools.run("browser_click", {"target": "Click me"}, {})
        check("click worked", "Clicked!" in out, out)

        out = tools.run("browser_type", {"target": "#name", "text": "Ada"}, {})
        check("typing did not error", not out.startswith("ERROR"), out)

        out = tools.run("browser_console_exec", {"code": "document.getElementById('name').value"}, {})
        check("javascript sees the value", "Ada" in out, out)

        out = tools.run("browser_navigate", {"url": f"http://127.0.0.1:{port}/second.html"}, {})
        check("navigation worked", "Second page" in out, out)

        out = tools.run("browser_scroll", {"direction": "down"}, {})
        check("scroll worked", not out.startswith("ERROR"), out)

        out = tools.run("browser_screenshot", {"path": "shots/page.png"}, {})
        check("screenshot saved", (workdir / "shots" / "page.png").is_file(), out)

        out = tools.run("browser_close", {}, {})
        check("browser closed", "closed" in out, out)
    finally:
        httpd.shutdown()

    print()
    if failures:
        print(f"{len(failures)} check(s) failed")
        return 1
    print("browser ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
