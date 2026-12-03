"""Build, test and launch local projects, and know whether it worked.

The existing app builder scaffolds and starts things. This adds what a
developer agent needs to close the loop:

 * `detect`: what kind of project is this and which commands build, test,
   lint and run it, read from the project's own files rather than guessed
 * `run_tests`: run the suite and return counts and failing test names instead
   of a wall of log, for pytest, unittest, jest/vitest, cargo and go
 * `launch`: start the app, then wait until it actually answers HTTP, or the
   process dies, or the timeout passes, and report which, with the log tail
 * a registry of launched apps, so they can be listed and stopped, and a
   port check so a launch never silently attaches to something else

Commands run through `sandbox`, so they are confined whenever bubblewrap is
available, and the caller is told when they are not.
"""

import json
import re
import shlex
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from . import sandbox
from .tools import _safe_path

_apps: dict[str, dict] = {}
_apps_lock = threading.Lock()
LOG_LINES = 400


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _project(path: str) -> Path:
    root = _safe_path(path or ".")
    if not root.is_dir():
        raise ValueError(f"no such project directory: {path}")
    return root


# ------------------------------------------------------------------ detect

def _node_manager(root: Path) -> str:
    for lock, manager in (("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "yarn"), ("bun.lockb", "bun")):
        if (root / lock).is_file():
            return manager
    return "npm"


def _run_script(manager: str, script: str) -> str:
    return f"{manager} test" if script == "test" and manager in ("npm", "yarn", "pnpm") else f"{manager} run {script}"


def detect(project: str = ".") -> dict:
    """Describe a project from the files in it. Never guesses a command it cannot see."""
    root = _project(project)
    info: dict = {"project": project, "kinds": [], "package_manager": None,
                  "commands": {}, "port": None, "notes": []}
    commands: dict[str, str] = info["commands"]

    package = _read_json(root / "package.json")
    if package:
        info["kinds"].append("node")
        manager = _node_manager(root)
        info["package_manager"] = manager
        scripts = package.get("scripts") or {}
        deps = {**(package.get("dependencies") or {}), **(package.get("devDependencies") or {})}
        for name in ("build", "test", "lint", "typecheck"):
            if name in scripts:
                commands[name] = _run_script(manager, name)
        for name in ("dev", "start", "preview"):
            if name in scripts:
                commands.setdefault("run", _run_script(manager, name))
        for framework in ("next", "vite", "react", "vue", "svelte", "express", "fastify", "jest", "vitest"):
            if framework in deps:
                info["kinds"].append(framework)
        if "vite" in deps:
            info["port"] = 5173
        elif "next" in deps:
            info["port"] = 3000
        if not (root / "node_modules").is_dir():
            info["notes"].append("dependencies are not installed (no node_modules)")
        if "test" in scripts and "no test specified" in scripts["test"]:
            commands.pop("test", None)
            info["notes"].append("package.json has the placeholder test script, so there are no tests")

    python_markers = [n for n in ("pyproject.toml", "requirements.txt", "setup.py", "setup.cfg", "Pipfile")
                      if (root / n).is_file()]
    if python_markers:
        info["kinds"].append("python")
        text = ""
        for name in ("pyproject.toml", "requirements.txt", "setup.cfg"):
            if (root / name).is_file():
                text += (root / name).read_text(errors="ignore").lower()
        has_tests = (root / "tests").is_dir() or any(root.glob("test_*.py")) or any(root.glob("*_test.py"))
        if "pytest" in text or (root / "pytest.ini").is_file() or (root / "conftest.py").is_file():
            commands.setdefault("test", "python -m pytest -q")
            info["kinds"].append("pytest")
        elif has_tests:
            commands.setdefault("test", "python -m unittest discover -v")
            info["kinds"].append("unittest")
        if "ruff" in text:
            commands.setdefault("lint", "ruff check .")
        for framework in ("fastapi", "flask", "django"):
            if framework in text:
                info["kinds"].append(framework)
        if (root / "main.py").is_file() and "fastapi" in text:
            commands.setdefault("run", "python -m uvicorn main:app --host 127.0.0.1 --port 8000")
            info["port"] = info["port"] or 8000
        elif (root / "manage.py").is_file():
            commands.setdefault("run", "python manage.py runserver 127.0.0.1:8000")
            info["port"] = info["port"] or 8000
        elif (root / "app" / "__main__.py").is_file() or (root / "__main__.py").is_file():
            commands.setdefault("run", "python -m app" if (root / "app" / "__main__.py").is_file() else "python .")

    if (root / "Cargo.toml").is_file():
        info["kinds"].append("rust")
        commands.setdefault("build", "cargo build")
        commands.setdefault("test", "cargo test")
        commands.setdefault("run", "cargo run")
    if (root / "go.mod").is_file():
        info["kinds"].append("go")
        commands.setdefault("build", "go build ./...")
        commands.setdefault("test", "go test ./...")
        commands.setdefault("run", "go run .")

    makefile = root / "Makefile"
    if makefile.is_file():
        info["kinds"].append("make")
        targets = set(re.findall(r"^([A-Za-z0-9_.-]+):", makefile.read_text(errors="ignore"), re.M))
        for name in ("build", "test", "lint", "run"):
            if name in targets:
                commands.setdefault(name, f"make {name}")

    if (root / "index.html").is_file() and not info["kinds"]:
        info["kinds"].append("static")
        info["notes"].append("a static site: nothing to build; publish_site serves it")
    if (root / ".git").is_dir():
        info["git"] = True
    info["kinds"] = list(dict.fromkeys(info["kinds"]))
    if not info["kinds"]:
        info["notes"].append("no recognised project files (package.json, pyproject.toml, Cargo.toml, go.mod, Makefile)")
    return info


# ------------------------------------------------------------ test parsing

def parse_test_output(output: str, returncode: int) -> dict:
    """Pull counts and failing names out of common test runners' output.

    Falls back to the exit code when the format is not recognised, and says so,
    rather than reporting a count it did not read.
    """
    text = output or ""
    result: dict = {"framework": "unknown", "passed": None, "failed": None, "skipped": None,
                    "failures": [], "ok": returncode == 0, "parsed": False}

    # pytest: "== 3 failed, 12 passed, 1 skipped in 0.5s ==" or "12 passed in 0.5s"
    if re.search(r"=+ .*(passed|failed|error).* in [\d.]+s", text) or re.search(r"^\s*\d+ (passed|failed)", text, re.M):
        counts: dict[str, int] = {}
        summary = re.findall(r"=+ (.*?(?:passed|failed|error).*?) in [\d.]+s", text) or \
            re.findall(r"^\s*(\d+ (?:passed|failed).*?) in [\d.]+s", text, re.M)
        for number, word in re.findall(r"(\d+)\s+(passed|failed|skipped|errors?)", summary[-1] if summary else ""):
            counts[word.rstrip("s") if word.startswith("error") else word] = int(number)
        result.update(framework="pytest", passed=counts.get("passed", 0),
                      failed=counts.get("failed", 0) + counts.get("error", 0),
                      skipped=counts.get("skipped", 0), parsed=True)
        result["failures"] = re.findall(r"^\s*FAILED\s+(\S+)", text, re.M) + re.findall(r"^\s*ERROR\s+(\S+)", text, re.M)
        return _finish(result, returncode)

    # unittest: "Ran 5 tests in 0.01s" then "OK" or "FAILED (failures=1, errors=2)"
    ran = re.search(r"^\s*Ran (\d+) tests? in", text, re.M)
    if ran:
        total = int(ran.group(1))
        failed = 0
        detail = re.search(r"FAILED \(([^)]*)\)", text)
        skipped = 0
        if detail:
            failed = sum(int(n) for n in re.findall(r"(?:failures|errors)=(\d+)", detail.group(1)))
            skip = re.search(r"skipped=(\d+)", detail.group(1))
            skipped = int(skip.group(1)) if skip else 0
        else:
            skip = re.search(r"OK \(.*skipped=(\d+)", text)
            skipped = int(skip.group(1)) if skip else 0
        result.update(framework="unittest", passed=max(total - failed - skipped, 0), failed=failed,
                      skipped=skipped, parsed=True)
        result["failures"] = re.findall(r"^\s*(?:FAIL|ERROR): (\S+ \([^)]*\))", text, re.M)
        return _finish(result, returncode)

    # jest / vitest: "Tests:  1 failed, 4 passed, 5 total"  /  "Tests  1 failed | 4 passed (5)"
    jest = re.search(r"^\s*Tests:\s+(.*?)\s*,?\s*(\d+) total", text, re.M)
    vitest = re.search(r"^\s*Tests\s+(.*?)\((\d+)\)", text, re.M)
    match = jest or vitest
    if match:
        section = match.group(1)
        grab = lambda word: int((re.search(rf"(\d+)\s+{word}", section) or [0, 0])[1])  # noqa: E731
        result.update(framework="jest" if jest else "vitest", passed=grab("passed"), failed=grab("failed"),
                      skipped=grab("skipped") + grab("todo"), parsed=True)
        result["failures"] = [m.strip() for m in re.findall(r"^\s*[●×✕]\s+(.+)$", text, re.M)][:30]
        return _finish(result, returncode)

    # cargo: "test result: FAILED. 3 passed; 1 failed; 0 ignored"
    cargo = re.findall(r"test result: (?:ok|FAILED)\. (\d+) passed; (\d+) failed; (\d+) ignored", text)
    if cargo:
        result.update(framework="cargo", passed=sum(int(c[0]) for c in cargo), failed=sum(int(c[1]) for c in cargo),
                      skipped=sum(int(c[2]) for c in cargo), parsed=True)
        result["failures"] = re.findall(r"^\s*test (\S+) \.\.\. FAILED", text, re.M)
        return _finish(result, returncode)

    # go: "--- FAIL: TestName", "ok  pkg 0.1s", "FAIL pkg"
    if re.search(r"^(ok|FAIL|---)\s", text, re.M) and ("--- " in text or re.search(r"^ok\s", text, re.M)):
        fails = re.findall(r"^\s*--- FAIL: (\S+)", text, re.M)
        passes = len(re.findall(r"^\s*--- PASS: ", text, re.M))
        packages_ok = len(re.findall(r"^ok\s", text, re.M))
        result.update(framework="go", passed=passes or packages_ok, failed=len(fails), skipped=0, parsed=True)
        result["failures"] = fails
        return _finish(result, returncode)

    # The project's own harness style: "all 49 checks passed" / "3 of 12 checks failed: a, b"
    own_ok = re.search(r"all (\d+) checks passed", text)
    own_bad = re.search(r"(\d+) of (\d+) checks failed:?\s*(.*)", text)
    if own_ok or own_bad:
        if own_bad:
            failed, total = int(own_bad.group(1)), int(own_bad.group(2))
            result.update(framework="check-harness", passed=total - failed, failed=failed, skipped=0, parsed=True)
            result["failures"] = [n.strip() for n in own_bad.group(3).split(",") if n.strip()]
        else:
            result.update(framework="check-harness", passed=int(own_ok.group(1)), failed=0, skipped=0, parsed=True)
        return _finish(result, returncode)

    return _finish(result, returncode)


def _finish(result: dict, returncode: int) -> dict:
    # The exit code is the authority on ok. A runner that printed "0 failed" but exited non-zero
    # (a crash, a collection error) must not be reported as a pass.
    result["ok"] = returncode == 0 and not (result.get("failed") or 0)
    if result["parsed"] and returncode != 0 and not result.get("failed"):
        result["note"] = "the runner exited non-zero with no failing tests listed: likely a collection or startup error"
    return result


def run_tests(project: str = ".", command: str = "", timeout: int = 600, focus: str = "") -> dict:
    """Run a project's tests. `command` overrides detection; `focus` narrows to a path or expression."""
    root = _project(project)
    chosen = (command or "").strip()
    source = "given"
    if not chosen:
        found = detect(project)
        chosen = found["commands"].get("test", "")
        source = "detected"
        if not chosen:
            return {"ran": False, "ok": False,
                    "error": "no test command found. " + "; ".join(found["notes"] or ["pass `command` explicitly"])}
    if focus:
        if not re.match(r"^[\w./:\-\[\]* =]+$", focus):
            return {"ran": False, "ok": False, "error": "focus may only contain letters, digits and . / : - [ ] * = space"}
        chosen = f"{chosen} {shlex.quote(focus)}"
    started = time.time()
    proc, confined, error = sandbox.run(chosen, str(root), max(5, min(int(timeout or 600), 3600)))
    if proc is None:
        return {"ran": False, "ok": False, "command": chosen, "error": error}
    combined = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()
    parsed = parse_test_output(combined, proc.returncode)
    return {"ran": True, "command": chosen, "command_source": source, "exit_code": proc.returncode,
            "seconds": round(time.time() - started, 1), "confined": confined, **parsed,
            "output_tail": combined[-2500:]}


def run_command(project: str, kind: str, timeout: int = 900) -> dict:
    """Run a detected build or lint command."""
    root = _project(project)
    found = detect(project)
    command = found["commands"].get(kind)
    if not command:
        return {"ran": False, "ok": False, "error": f"no {kind} command found for this project", "kinds": found["kinds"]}
    started = time.time()
    proc, confined, error = sandbox.run(command, str(root), max(5, min(int(timeout or 900), 3600)))
    if proc is None:
        return {"ran": False, "ok": False, "command": command, "error": error}
    combined = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()
    return {"ran": True, "ok": proc.returncode == 0, "command": command, "exit_code": proc.returncode,
            "seconds": round(time.time() - started, 1), "confined": confined, "output_tail": combined[-2500:]}


# ------------------------------------------------------------------ launch

def port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.4)
        return sock.connect_ex((host, int(port))) == 0


def _http_ok(url: str) -> tuple[bool, str]:
    try:
        with urllib.request.urlopen(url, timeout=2) as resp:  # noqa: S310 - loopback only, checked by caller
            return True, f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        return True, f"HTTP {exc.code}"  # the server answered, even if with an error page
    except (urllib.error.URLError, OSError, ConnectionError) as exc:
        return False, str(getattr(exc, "reason", exc))[:80]


def launch(project: str, command: str = "", port: int = 0, timeout: int = 45, name: str = "") -> dict:
    """Start an app and report whether it really came up.

    Outcomes, in `status`: "running" (answered HTTP), "exited" (the process
    died, with its exit code and log), "timeout" (alive but never answered),
    "port_in_use" (refused to start because something else holds the port) or
    "error". A non-"running" launch is stopped so nothing is left behind.
    """
    root = _project(project)
    found = detect(project)
    chosen = (command or "").strip() or found["commands"].get("run", "")
    if not chosen:
        return {"status": "error", "error": "no run command found. Pass `command`.", "kinds": found["kinds"]}
    use_port = int(port or found.get("port") or 0)
    if not use_port:
        return {"status": "error", "error": "could not tell which port the app uses. Pass `port`."}
    if not 1 <= use_port <= 65535:
        return {"status": "error", "error": f"port {use_port} is not valid"}
    if port_in_use(use_port):
        return {"status": "port_in_use", "port": use_port,
                "error": f"something is already listening on port {use_port}. Stop it or pick another port."}

    # Hand the port to the app the common ways, so a command that reads PORT works unchanged.
    env_command = f"PORT={use_port} {chosen}"
    proc, confined = sandbox.popen(env_command, str(root))
    app_id = uuid.uuid4().hex[:8]
    lines: list[str] = []
    entry = {"id": app_id, "name": name or root.name, "project": project, "command": chosen, "port": use_port,
             "proc": proc, "lines": lines, "started": time.time(), "confined": confined, "status": "starting"}

    def reader() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            lines.append(line.rstrip())
            if len(lines) > LOG_LINES:
                del lines[: len(lines) - LOG_LINES]
        proc.wait()

    threading.Thread(target=reader, daemon=True, name=f"app-{app_id}").start()
    with _apps_lock:
        _apps[app_id] = entry

    url = f"http://127.0.0.1:{use_port}/"
    deadline = time.time() + max(3, min(int(timeout or 45), 300))
    last = "no response yet"
    while time.time() < deadline:
        code = proc.poll()
        if code is not None:
            time.sleep(0.1)  # let the reader drain the last lines
            entry["status"] = "exited"
            return {"status": "exited", "exit_code": code, "id": app_id, "command": chosen,
                    "error": f"the process exited with code {code} before it served anything",
                    "log_tail": "\n".join(lines[-30:])}
        ok, last = _http_ok(url)
        if ok:
            entry["status"] = "running"
            return {"status": "running", "id": app_id, "url": url, "port": use_port, "command": chosen,
                    "answered": last, "confined": confined, "log_tail": "\n".join(lines[-10:])}
        time.sleep(0.3)

    stop(app_id)
    return {"status": "timeout", "id": app_id, "port": use_port, "command": chosen,
            "error": f"the process stayed up but nothing answered on {url} within {timeout}s (last: {last}). "
                     "It was stopped.",
            "log_tail": "\n".join(lines[-30:])}


def list_apps() -> list[dict]:
    out = []
    with _apps_lock:
        entries = list(_apps.values())
    for e in entries:
        alive = e["proc"].poll() is None
        if not alive and e["status"] in ("running", "starting"):
            e["status"] = "exited"
        out.append({"id": e["id"], "name": e["name"], "status": e["status"] if alive or e["status"] != "running" else "exited",
                    "alive": alive, "port": e["port"], "url": f"http://127.0.0.1:{e['port']}/",
                    "command": e["command"], "uptime_s": int(time.time() - e["started"])})
    return out


def app_logs(app_id: str, tail: int = 60) -> str | None:
    with _apps_lock:
        entry = _apps.get(app_id)
    if not entry:
        return None
    return "\n".join(entry["lines"][-max(1, min(int(tail or 60), LOG_LINES)):]) or "(no output yet)"


def stop(app_id: str) -> dict:
    with _apps_lock:
        entry = _apps.get(app_id)
    if not entry:
        raise KeyError(app_id)
    proc = entry["proc"]
    if proc.poll() is None:
        _terminate(proc)
    entry["status"] = "stopped"
    return {"id": app_id, "status": "stopped", "port_free": not port_in_use(entry["port"])}


def _terminate(proc: subprocess.Popen) -> None:
    """Stop the process and the children a shell may have started under it."""
    import os
    import signal
    try:
        parent = proc.pid
        for pid in _descendants(parent):
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            for pid in _descendants(parent):
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            proc.kill()
            proc.wait(timeout=5)
    except Exception:  # noqa: BLE001 - stopping must never raise into the caller
        pass


def _descendants(pid: int) -> list[int]:
    """Child process ids, found through /proc (no psutil dependency); empty where /proc is absent."""
    found: list[int] = []
    try:
        pending = [pid]
        table: dict[int, list[int]] = {}
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
                table.setdefault(int(fields[1]), []).append(int(entry.name))
            except (OSError, IndexError, ValueError):
                continue
        while pending:
            current = pending.pop()
            for child in table.get(current, []):
                found.append(child)
                pending.append(child)
    except OSError:
        pass
    return found


def stop_all() -> int:
    count = 0
    for entry in list_apps():
        if entry["alive"]:
            stop(entry["id"])
            count += 1
    return count


def reset() -> None:
    stop_all()
    with _apps_lock:
        _apps.clear()


__all__ = ["detect", "run_tests", "run_command", "launch", "stop", "stop_all", "list_apps", "app_logs",
           "port_in_use", "parse_test_output", "reset"]
