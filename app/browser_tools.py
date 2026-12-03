"""Browser tools backed by Playwright (Chromium).

Playwright's sync API is bound to the thread that created it, and each chat turn
runs on a fresh worker thread. So the browser lives in one dedicated thread and
every action is submitted to it through a queue.
"""

import queue
import threading
import time

from .config import cfg
from .tools import tool

START_TIMEOUT = 90
ACTION_TIMEOUT = 120

_SNAPSHOT_JS = """
() => {
  const sel = 'a,button,input,textarea,select,[role=button],[role=link],[onclick]';
  const els = [...document.querySelectorAll(sel)].filter((el) => {
    const r = el.getBoundingClientRect();
    return r.width > 1 && r.height > 1;
  }).slice(0, 80);
  els.forEach((el, i) => el.setAttribute('data-agent-ref', String(i + 1)));
  return els.map((el, i) => ({
    ref: String(i + 1),
    tag: el.tagName.toLowerCase(),
    text: (el.innerText || el.value || el.placeholder || el.getAttribute('aria-label') || '')
      .replace(/\\s+/g, ' ').trim().slice(0, 90),
    type: el.getAttribute('type') || '',
  }));
}
"""


class _Worker:
    def __init__(self) -> None:
        self.queue: queue.Queue = queue.Queue()
        self.ready = threading.Event()
        self.error: Exception | None = None
        threading.Thread(target=self._run, daemon=True, name="browser").start()
        if not self.ready.wait(START_TIMEOUT):
            raise RuntimeError("browser did not start in time")
        if self.error:
            raise self.error

    def _run(self) -> None:
        try:
            from playwright.sync_api import sync_playwright

            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch(
                args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"]
            )
            self._page = None
        except Exception as exc:  # noqa: BLE001 - reported to the caller
            self.error = exc
            self.ready.set()
            return
        self.ready.set()

        while True:
            item = self.queue.get()
            if item is None:
                break
            fn, box, done = item
            try:
                box["result"] = fn(self)
            except Exception as exc:  # noqa: BLE001 - surfaced as a tool error
                box["error"] = exc
            finally:
                done.set()

    def page(self):
        if self._page is None:
            self._page = self._browser.new_page(viewport={"width": 1280, "height": 900})
            self._page.set_default_timeout(20000)
        return self._page

    def call(self, fn, timeout: int = ACTION_TIMEOUT):
        box: dict = {}
        done = threading.Event()
        self.queue.put((fn, box, done))
        if not done.wait(timeout):
            raise TimeoutError(f"browser action timed out after {timeout}s")
        if "error" in box:
            raise box["error"]
        return box.get("result")

    def shutdown(self) -> None:
        try:
            self.queue.put(None)
        except Exception:  # noqa: BLE001
            pass


_worker: _Worker | None = None
_guard = threading.Lock()


def _w() -> _Worker:
    global _worker
    with _guard:
        if _worker is None:
            _worker = _Worker()
        return _worker


def _launch_error() -> str:
    return ("ERROR: the browser could not start. Install it once with "
            "`python -m playwright install chromium` and try again.")


def _describe(page) -> str:
    title = page.title()
    try:
        body = page.inner_text("body")
    except Exception:  # noqa: BLE001
        body = ""
    elements = page.evaluate(_SNAPSHOT_JS)
    lines = [f"url: {page.url}", f"title: {title}", "", "text:"]
    lines.append(" ".join(body.split())[:2500] or "(empty)")
    if elements:
        lines.append("")
        lines.append("interactive elements (use the ref number):")
        for el in elements:
            label = el["text"] or el["type"] or el["tag"]
            lines.append(f"  [{el['ref']}] <{el['tag']}> {label}")
    return "\n".join(lines)


def _resolve(page, target: str) -> str:
    """Turn a ref number, a CSS selector or visible text into a selector."""
    target = str(target).strip()
    if target.isdigit():
        return f'[data-agent-ref="{target}"]'
    if target.startswith((".", "#", "[", "/", "css=")):
        return target
    return f"text={target}"


@tool("browser_navigate", "Open a URL in the agent's browser and return the page text plus clickable elements.",
      {"url": {"type": "string"}}, ["url"], risk="medium", category="browser")
def browser_navigate(url: str, ctx=None) -> str:
    if not url.startswith(("http://", "https://", "file://")):
        return "ERROR: url must start with http://, https:// or file://"

    def action(worker):
        page = worker.page()
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_timeout(600)
        return _describe(page)

    try:
        return _w().call(action)
    except RuntimeError:
        return _launch_error()
    except Exception as exc:  # noqa: BLE001
        return f"ERROR: could not open {url}: {exc}"


@tool("browser_view", "Re-read the current page: text and interactive elements with their refs.", {},
      risk="low", category="browser")
def browser_view(ctx=None) -> str:
    try:
        return _w().call(lambda w: _describe(w.page()))
    except RuntimeError:
        return _launch_error()
    except Exception as exc:  # noqa: BLE001
        return f"ERROR: {exc}"


@tool("browser_click", "Click an element by ref number, CSS selector or visible text.",
      {"target": {"type": "string", "description": "Ref number from browser_view, a CSS selector, or the visible text."}},
      ["target"], risk="medium", category="browser")
def browser_click(target: str, ctx=None) -> str:
    def action(worker):
        page = worker.page()
        page.click(_resolve(page, target), timeout=15000)
        page.wait_for_timeout(700)
        return _describe(page)

    try:
        return _w().call(action)
    except RuntimeError:
        return _launch_error()
    except Exception as exc:  # noqa: BLE001
        return f"ERROR: could not click {target}: {exc}"


@tool("browser_type", "Type into a field. Set submit to press Enter afterwards.",
      {"target": {"type": "string"}, "text": {"type": "string"},
       "submit": {"type": "boolean", "description": "Press Enter after typing."}},
      ["target", "text"], risk="medium", category="browser")
def browser_type(target: str, text: str, submit: bool = False, ctx=None) -> str:
    def action(worker):
        page = worker.page()
        selector = _resolve(page, target)
        page.fill(selector, text, timeout=15000)
        if submit:
            page.press(selector, "Enter")
            page.wait_for_timeout(900)
        return _describe(page)

    try:
        return _w().call(action)
    except RuntimeError:
        return _launch_error()
    except Exception as exc:  # noqa: BLE001
        return f"ERROR: could not type into {target}: {exc}"


@tool("browser_press_key", "Press a key on the focused element, e.g. Enter, Tab, Escape, ArrowDown.",
      {"key": {"type": "string"}}, ["key"], risk="medium", category="browser")
def browser_press_key(key: str, ctx=None) -> str:
    def action(worker):
        page = worker.page()
        page.keyboard.press(key)
        page.wait_for_timeout(500)
        return _describe(page)

    try:
        return _w().call(action)
    except RuntimeError:
        return _launch_error()
    except Exception as exc:  # noqa: BLE001
        return f"ERROR: {exc}"


@tool("browser_scroll", "Scroll the page up or down by one screen.",
      {"direction": {"type": "string", "enum": ["up", "down"]}},
      risk="medium", category="browser")
def browser_scroll(direction: str = "down", ctx=None) -> str:
    delta = 900 if direction != "up" else -900

    def action(worker):
        page = worker.page()
        page.mouse.wheel(0, delta)
        page.wait_for_timeout(600)
        return _describe(page)

    try:
        return _w().call(action)
    except RuntimeError:
        return _launch_error()
    except Exception as exc:  # noqa: BLE001
        return f"ERROR: {exc}"


@tool("browser_console_exec", "Run JavaScript in the page and return the result.",
      {"code": {"type": "string", "description": "An expression or function body."}}, ["code"],
      risk="high", category="browser")
def browser_console_exec(code: str, ctx=None) -> str:
    def action(worker):
        page = worker.page()
        result = page.evaluate(code)
        import json as _json
        return _json.dumps(result, default=str)[:4000]

    try:
        return _w().call(action)
    except RuntimeError:
        return _launch_error()
    except Exception as exc:  # noqa: BLE001
        return f"ERROR: {exc}"


@tool("browser_screenshot", "Save a PNG screenshot of the page into the workspace.",
      {"path": {"type": "string", "description": "Where to save it, e.g. shots/home.png"}},
      risk="low", category="browser")
def browser_screenshot(path: str = "screenshot.png", ctx=None) -> str:
    from .tools import _safe_path  # local import: avoids a cycle at module load

    target = _safe_path(path or "screenshot.png")
    target.parent.mkdir(parents=True, exist_ok=True)

    def action(worker):
        worker.page().screenshot(path=str(target), full_page=False)
        return f"saved {target.relative_to(cfg.workspace)}"

    try:
        return _w().call(action)
    except RuntimeError:
        return _launch_error()
    except Exception as exc:  # noqa: BLE001
        return f"ERROR: {exc}"


@tool("browser_close", "Close the browser and free its memory.", {}, risk="low", category="browser")
def browser_close(ctx=None) -> str:
    global _worker
    with _guard:
        if _worker is not None:
            _worker.shutdown()
            _worker = None
    time.sleep(0.2)
    return "browser closed"
