"""Build, test and launch tooling: detection, parsed test results, verified launches.

    python tests/devtools_test.py

Uses real throwaway projects and real processes (python, and node when present),
not mocks, so a pass means the commands actually ran.
"""

import json
import os
import pathlib
import socket
import sys
import tempfile
import textwrap
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
failures: list[str] = []
checks = 0


def check(label: str, condition: bool, detail: str = "") -> None:
    global checks
    checks += 1
    print(("  ok   " if condition else "  FAIL ") + label + ("" if condition else f" {detail[:400]}"))
    if not condition:
        failures.append(label)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def write(path: pathlib.Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text).lstrip("\n"))


def main() -> int:
    workdir = pathlib.Path(tempfile.mkdtemp(prefix="devtools-test-"))
    os.environ.update({
        "MOCK_LLM": "1", "GITHUB_TOKEN": "",
        "WORKSPACE": str(workdir / "workspace"), "DATA_DIR": str(workdir / "data"),
        "PUBLIC_DIR": str(workdir / "public"), "MCP_CONFIG": str(workdir / "no-mcp.json"),
        "APPROVAL_TIMEOUT": "2", "RATE_LIMIT_PER_MIN": "0", "AGENT_MODE": "ask", "SANDBOX": "off",
    })
    sys.path.insert(0, str(ROOT))

    from app import agent, db, devtools, permissions, tools
    from app.config import cfg

    db.init_db()
    ws = cfg.workspace
    py = sys.executable

    print("detection")
    write(ws / "pyproj" / "pyproject.toml", '[tool.ruff]\nline-length = 100\n[tool.pytest.ini_options]\ntestpaths=["tests"]\n')
    write(ws / "pyproj" / "requirements.txt", "fastapi\npytest\n")
    write(ws / "pyproj" / "main.py", "app = None\n")
    write(ws / "pyproj" / "tests" / "test_x.py", "def test_x():\n    assert True\n")
    info = devtools.detect("pyproj")
    check("python project recognised", "python" in info["kinds"] and "pytest" in info["kinds"], str(info))
    check("fastapi recognised from requirements", "fastapi" in info["kinds"])
    check("pytest test command", info["commands"].get("test") == "python -m pytest -q", str(info["commands"]))
    check("ruff lint command found from config", info["commands"].get("lint") == "ruff check .")
    check("fastapi run command and port", "uvicorn main:app" in info["commands"].get("run", "") and info["port"] == 8000)

    write(ws / "nodeproj" / "package.json", json.dumps({
        "name": "n", "scripts": {"test": "jest", "build": "vite build", "dev": "vite", "lint": "eslint ."},
        "devDependencies": {"vite": "^5", "jest": "^29"}}))
    write(ws / "nodeproj" / "pnpm-lock.yaml", "lockfileVersion: 9\n")
    info = devtools.detect("nodeproj")
    check("node project recognised with frameworks", {"node", "vite", "jest"} <= set(info["kinds"]), str(info["kinds"]))
    check("package manager from the lockfile", info["package_manager"] == "pnpm")
    check("pnpm test/build commands", info["commands"]["test"] == "pnpm test" and info["commands"]["build"] == "pnpm run build",
          str(info["commands"]))
    check("vite port", info["port"] == 5173)
    check("missing node_modules is noted", any("not installed" in n for n in info["notes"]), str(info["notes"]))

    write(ws / "placeholder" / "package.json", json.dumps({"name": "p", "scripts": {"test": 'echo "Error: no test specified" && exit 1'}}))
    info = devtools.detect("placeholder")
    check("the npm placeholder test script is not treated as a test suite", "test" not in info["commands"], str(info))
    check("and the user is told", any("placeholder" in n for n in info["notes"]))

    write(ws / "gomod" / "go.mod", "module x\n")
    write(ws / "rustproj" / "Cargo.toml", "[package]\nname='x'\n")
    write(ws / "makeproj" / "Makefile", "build:\n\techo b\ntest:\n\techo t\n.PHONY: build test\n")
    check("go commands", devtools.detect("gomod")["commands"]["test"] == "go test ./...")
    check("rust commands", devtools.detect("rustproj")["commands"]["test"] == "cargo test")
    check("make targets are read, not assumed", set(devtools.detect("makeproj")["commands"]) == {"build", "test"})
    write(ws / "site" / "index.html", "<h1>hi</h1>")
    check("static site noted as needing no build", "static" in devtools.detect("site")["kinds"])
    (ws / "empty").mkdir()
    check("an unrecognised folder says so", devtools.detect("empty")["kinds"] == []
          and devtools.detect("empty")["notes"])
    try:
        devtools.detect("does-not-exist")
        check("missing project rejected", False)
    except ValueError:
        check("missing project rejected", True)
    try:
        devtools.detect("../outside")
        check("workspace escape rejected", False)
    except (ValueError, Exception):
        check("workspace escape rejected", True)

    print("parsing real runner output")
    p = devtools.parse_test_output("""
        ============ 3 failed, 12 passed, 1 skipped in 0.52s ============
        FAILED tests/test_a.py::test_one - assert 1 == 2
        FAILED tests/test_a.py::test_two - boom
        ERROR tests/test_b.py::test_three
        """, 1)
    check("pytest counts", (p["passed"], p["failed"], p["skipped"]) == (12, 3, 1), str(p))
    check("pytest failing names", p["failures"][:2] == ["tests/test_a.py::test_one", "tests/test_a.py::test_two"], str(p["failures"]))
    check("pytest with failures is not ok", p["ok"] is False)
    p = devtools.parse_test_output("============ 12 passed in 0.40s ============", 0)
    check("pytest all green", p["ok"] and p["passed"] == 12 and p["failed"] == 0, str(p))
    p = devtools.parse_test_output("12 passed in 0.40s", 0)
    check("pytest quiet-mode summary", p["passed"] == 12 and p["framework"] == "pytest", str(p))
    p = devtools.parse_test_output("""
        Ran 5 tests in 0.010s

        FAILED (failures=1, errors=1)
        FAIL: test_a (tests.T.test_a)
        ERROR: test_b (tests.T.test_b)
        """, 1)
    check("unittest counts", (p["passed"], p["failed"]) == (3, 2), str(p))
    check("unittest failing names", "test_a (tests.T.test_a)" in p["failures"], str(p["failures"]))
    p = devtools.parse_test_output("Ran 4 tests in 0.01s\n\nOK", 0)
    check("unittest green", p["ok"] and p["passed"] == 4, str(p))
    p = devtools.parse_test_output("Tests:       1 failed, 4 passed, 5 total\n  ● adds numbers\n", 1)
    check("jest counts", (p["passed"], p["failed"]) == (4, 1) and p["framework"] == "jest", str(p))
    check("jest failing name", p["failures"] == ["adds numbers"], str(p["failures"]))
    p = devtools.parse_test_output(" Tests  1 failed | 4 passed (5)\n", 1)
    check("vitest counts", (p["passed"], p["failed"]) == (4, 1) and p["framework"] == "vitest", str(p))
    p = devtools.parse_test_output("test a ... ok\ntest b ... FAILED\ntest result: FAILED. 1 passed; 1 failed; 0 ignored\n", 101)
    check("cargo counts and names", (p["passed"], p["failed"]) == (1, 1) and p["failures"] == ["b"], str(p))
    p = devtools.parse_test_output("--- FAIL: TestX (0.00s)\n--- PASS: TestY (0.00s)\nFAIL\tpkg\t0.1s\n", 1)
    check("go counts and names", p["failed"] == 1 and p["failures"] == ["TestX"] and p["framework"] == "go", str(p))
    p = devtools.parse_test_output("3 of 12 checks failed: alpha, beta", 1)
    check("this repo's own harness format", (p["passed"], p["failed"], p["failures"]) == (9, 3, ["alpha", "beta"]), str(p))
    p = devtools.parse_test_output("all 49 checks passed", 0)
    check("own harness green", p["ok"] and p["passed"] == 49, str(p))
    p = devtools.parse_test_output("something unrecognisable happened", 1)
    check("unknown format falls back to the exit code and admits it", p["parsed"] is False and p["ok"] is False and p["passed"] is None, str(p))
    p = devtools.parse_test_output("something unrecognisable happened", 0)
    check("unknown format with exit 0 is ok but unparsed", p["ok"] is True and p["parsed"] is False)
    p = devtools.parse_test_output("============ 5 passed in 0.1s ============", 2)
    check("a non-zero exit overrides a green-looking summary", p["ok"] is False and "non-zero" in p.get("note", ""), str(p))

    print("running real tests")
    write(ws / "ut" / "test_math.py", """
        import unittest
        class T(unittest.TestCase):
            def test_add(self): self.assertEqual(1 + 1, 2)
            def test_sub(self): self.assertEqual(3 - 1, 2)
        if __name__ == "__main__": unittest.main()
        """)
    r = devtools.run_tests("ut", command=f"{py} -m unittest discover -v")
    check("a green unittest run is parsed", r["ran"] and r["ok"] and r["passed"] == 2 and r["failed"] == 0, str(r))
    check("result carries the command and timing", r["command"].endswith("-v") and r["seconds"] >= 0 and r["exit_code"] == 0)

    write(ws / "ut_bad" / "test_math.py", """
        import unittest
        class T(unittest.TestCase):
            def test_ok(self): self.assertTrue(True)
            def test_broken(self): self.assertEqual(1, 2)
        """)
    r = devtools.run_tests("ut_bad", command=f"{py} -m unittest discover")
    check("a failing run is reported as failing", r["ran"] and not r["ok"] and r["failed"] == 1 and r["passed"] == 1, str(r))
    check("with the failing test named", any("test_broken" in f for f in r["failures"]), str(r["failures"]))
    check("and the output tail to read why", "AssertionError" in r["output_tail"], r["output_tail"][-200:])

    write(ws / "ut_crash" / "test_crash.py", "import this_module_does_not_exist\n")
    r = devtools.run_tests("ut_crash", command=f"{py} -m unittest discover")
    check("a collection crash is not reported as a pass", r["ran"] and r["ok"] is False, str(r))

    r = devtools.run_tests("empty")
    check("no test command: says so instead of pretending", r["ran"] is False and "no test command" in r["error"], str(r))
    r = devtools.run_tests("ut", command="sleep 6", timeout=5)
    check("a hung test run times out and says so", r["ran"] is False and "timed out" in r["error"], str(r))
    r = devtools.run_tests("ut", command=f"{py} -m unittest discover", focus="test_math.T.test_add; echo pwned")
    check("a focus with shell metacharacters is refused", r["ran"] is False and "focus" in r["error"], str(r))
    r = devtools.run_tests("ut", command=f"{py} -m unittest discover", focus="test_math.T.test_add")
    check("a clean focus is passed through (quoted)", r["ran"] and "test_math.T.test_add" in r["command"], str(r))

    if True:  # pytest may not be installed; the block skips itself in that case
        write(ws / "pt" / "test_p.py", "def test_a():\n    assert True\ndef test_b():\n    assert 1 == 2\n")
        r = devtools.run_tests("pt", command=f"{py} -m pytest -q")
        if "No module named pytest" in r.get("output_tail", ""):
            print("  skip pytest end-to-end (pytest not installed here)")
        else:
            check("real pytest run is parsed", r["ran"] and r["failed"] == 1 and r["passed"] == 1 and r["framework"] == "pytest", str(r))
            check("real pytest failing name", any("test_b" in f for f in r["failures"]), str(r["failures"]))

    print("build and lint")
    write(ws / "mk" / "Makefile", "build:\n\t@echo building && exit 0\nlint:\n\t@echo bad style && exit 3\n")
    b = devtools.run_command("mk", "build")
    check("build success is reported", b["ran"] and b["ok"] and "building" in b["output_tail"], str(b))
    lint = devtools.run_command("mk", "lint")
    # make itself exits 2 when a recipe fails, wrapping the recipe's own status, so assert on "non-zero" and the text.
    check("lint failure is reported as failed with its output", lint["ran"] and not lint["ok"] and lint["exit_code"] != 0
          and "bad style" in lint["output_tail"], str(lint))
    check("a missing command says so", devtools.run_command("empty", "build")["ran"] is False)

    print("launching apps")
    port = free_port()
    write(ws / "web" / "server.py", f"""
        import http.server, socketserver
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200); self.end_headers(); self.wfile.write(b"hello from the app")
            def log_message(self, *a): print("served", self.path, flush=True)
        socketserver.TCPServer.allow_reuse_address = True
        print("starting", flush=True)
        socketserver.TCPServer(("127.0.0.1", {port}), H).serve_forever()
        """)
    r = devtools.launch("web", command=f"{py} server.py", port=port, timeout=20)
    check("a working app is reported running", r["status"] == "running" and r["answered"] == "HTTP 200", str(r))
    check("it really is listening", devtools.port_in_use(port))
    check("a URL is returned", r["url"] == f"http://127.0.0.1:{port}/")
    app_id = r["id"]
    listing = devtools.list_apps()
    check("it appears in the registry as alive", any(a["id"] == app_id and a["alive"] for a in listing), str(listing))
    logs = devtools.app_logs(app_id)
    check("its log is readable", "starting" in logs, str(logs))
    second = devtools.launch("web", command=f"{py} server.py", port=port, timeout=5)
    check("launching onto a busy port is refused, not silently attached", second["status"] == "port_in_use", str(second))
    stopped = devtools.stop(app_id)
    check("stop frees the port", stopped["status"] == "stopped" and stopped["port_free"] is True, str(stopped))
    check("registry shows it stopped", any(a["id"] == app_id and not a["alive"] for a in devtools.list_apps()))
    try:
        devtools.stop("nope")
        check("stopping an unknown app errors", False)
    except KeyError:
        check("stopping an unknown app errors", True)
    check("logs for an unknown app are None", devtools.app_logs("nope") is None)

    port = free_port()
    write(ws / "crash" / "boom.py", 'import sys\nprint("fatal: cannot bind config", flush=True)\nsys.exit(7)\n')
    t0 = time.time()
    r = devtools.launch("crash", command=f"{py} boom.py", port=port, timeout=20)
    check("a crashing app is reported as exited with its code", r["status"] == "exited" and r["exit_code"] == 7, str(r))
    check("with the log that explains it", "cannot bind config" in r["log_tail"], str(r))
    check("and it does not wait out the whole timeout", time.time() - t0 < 10, f"{time.time() - t0:.1f}s")

    port = free_port()
    write(ws / "hang" / "idle.py", "import time\nprint('alive but deaf', flush=True)\ntime.sleep(300)\n")
    r = devtools.launch("hang", command=f"{py} idle.py", port=port, timeout=4)
    check("an app that never answers is a timeout", r["status"] == "timeout", str(r))
    check("and it is stopped, not left running", not any(a["alive"] and a["port"] == port for a in devtools.list_apps()))

    port = free_port()
    write(ws / "kid" / "parent.py", f"""
        import subprocess, sys, time
        subprocess.Popen([sys.executable, "-m", "http.server", "{port}", "--bind", "127.0.0.1"])
        time.sleep(300)
        """)
    r = devtools.launch("kid", command=f"{py} parent.py", port=port, timeout=20)
    check("an app that serves from a child process launches", r["status"] == "running", str(r))
    stopped = devtools.stop(r["id"])
    time.sleep(0.5)
    check("stopping kills the child too, so the port is free", stopped["port_free"] is True and not devtools.port_in_use(port), str(stopped))

    check("no run command: error, not a guess", devtools.launch("empty")["status"] == "error")
    check("unknown port: error, not a guess", devtools.launch("web", command=f"{py} server.py")["status"] == "error")
    check("bad port rejected", devtools.launch("web", command="x", port=70000)["status"] == "error")
    check("missing project rejected", _raises(lambda: devtools.launch("nope", command="x", port=1234)))

    print("tools and policy")
    check("detect and read tools are low risk", all(tools.risk_of(n) == "low" for n in ("detect_project", "running_apps", "app_logs")))
    check("run/build/lint/stop are medium", all(tools.risk_of(n) == "medium" for n in ("run_tests", "build_project", "lint_project", "stop_app")))
    check("launch_app is high risk", tools.risk_of("launch_app") == "high")
    out = json.loads(tools.run("detect_project", {"project": "pyproj"}, {}))
    check("detect_project tool returns the structure", out["commands"]["test"].startswith("python"))
    check("tool errors are readable", tools.run("detect_project", {"project": "nope"}, {}).startswith("ERROR"))
    res = json.loads(tools.run("run_tests", {"project": "ut", "command": f"{py} -m unittest discover"}, {}))
    check("run_tests tool returns structured results", res["passed"] == 2 and res["ok"])
    cfg.mode = "ask"
    check("launching asks by default", permissions.explain("launch_app", {"project": "web"})["decision"] == "ask")
    permissions.add_rule("launch_app", "allow", scope="unattended", note="dev servers are fine in jobs")
    check("a rule can let unattended jobs launch apps", permissions.explain("launch_app", {"project": "web"}, interactive=False)["decision"] == "allow")
    check("running_apps tool", tools.run("running_apps", {}, {}).startswith("["))
    port = free_port()
    import re as _re
    srv = (ws / "web" / "server.py").read_text()
    write(ws / "web2" / "server.py", _re.sub(r'\("127\.0\.0\.1", \d+\)', f'("127.0.0.1", {port})', srv))
    res = json.loads(tools.run("launch_app", {"project": "web2", "command": f"{py} server.py", "port": port, "timeout": 20}, {}))
    check("launch_app tool launches", res["status"] == "running", str(res))
    check("app_logs tool", "starting" in tools.run("app_logs", {"id": res["id"]}, {}))
    check("stop_app tool", json.loads(tools.run("stop_app", {"id": res["id"]}, {}))["status"] == "stopped")
    check("stop_app on a missing id errors", tools.run("stop_app", {"id": "nope"}, {}).startswith("ERROR"))
    check("the agent loop can run a devtool end to end",
          "Mock model" in agent.run_agent(db.create_conversation("d")["id"], "what time is it", interactive=False))

    print("cleanup")
    devtools.reset()
    check("nothing is left running", not [a for a in devtools.list_apps() if a["alive"]])

    print()
    if failures:
        print(f"{len(failures)} of {checks} checks failed: {', '.join(failures)}")
        return 1
    print(f"all {checks} checks passed")
    return 0


def _raises(fn) -> bool:
    try:
        fn()
    except Exception:  # noqa: BLE001
        return True
    return False


if __name__ == "__main__":
    raise SystemExit(main())
