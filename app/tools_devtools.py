"""Tools to detect, build, test and launch local projects."""

import json

from . import devtools
from .tools import tool

PROJECT = {"type": "string", "description": "Project directory inside the workspace. Default: the workspace."}


def _json(value) -> str:
    return json.dumps(value, indent=2, default=str)


def _guard(fn, *args, **kwargs) -> str:
    try:
        return _json(fn(*args, **kwargs))
    except ValueError as exc:
        return f"ERROR: {exc}"


@tool("detect_project",
      "Inspect a project's files and report its kind, package manager and the exact commands that build, "
      "test, lint and run it. Run this first in an unfamiliar project instead of guessing commands.",
      {"project": PROJECT}, risk="low", category="devtools")
def detect_project(project: str = ".", ctx=None) -> str:
    return _guard(devtools.detect, project)


@tool("run_tests",
      "Run a project's tests and get structured results: framework, passed, failed, skipped and the names "
      "of failing tests, plus the output tail. Detects the test command unless you pass one.",
      {"project": PROJECT, "command": {"type": "string", "description": "Override the detected command."},
       "focus": {"type": "string", "description": "A test path or -k style expression to narrow the run."},
       "timeout": {"type": "integer", "description": "Seconds, default 600."}},
      risk="medium", category="devtools")
def run_tests(project: str = ".", command: str = "", focus: str = "", timeout: int = 600, ctx=None) -> str:
    return _guard(devtools.run_tests, project, command, timeout, focus)


@tool("build_project", "Run a project's detected build command and report success with the output tail.",
      {"project": PROJECT, "timeout": {"type": "integer"}}, risk="medium", category="devtools")
def build_project(project: str = ".", timeout: int = 900, ctx=None) -> str:
    return _guard(devtools.run_command, project, "build", timeout)


@tool("lint_project", "Run a project's detected lint command and report success with the output tail.",
      {"project": PROJECT, "timeout": {"type": "integer"}}, risk="medium", category="devtools")
def lint_project(project: str = ".", timeout: int = 600, ctx=None) -> str:
    return _guard(devtools.run_command, project, "lint", timeout)


@tool("launch_app",
      "Start a project's app and wait until it actually answers HTTP. Reports running (with the URL), "
      "exited (with the exit code and log), timeout, or port_in_use. A failed launch is stopped, never left "
      "running. Use stop_app when you are done.",
      {"project": PROJECT, "command": {"type": "string", "description": "Override the detected run command."},
       "port": {"type": "integer"}, "timeout": {"type": "integer", "description": "Seconds to wait, default 45."},
       "name": {"type": "string"}},
      risk="high", category="devtools")
def launch_app(project: str = ".", command: str = "", port: int = 0, timeout: int = 45, name: str = "",
               ctx=None) -> str:
    return _guard(devtools.launch, project, command, port, timeout, name)


@tool("running_apps", "List apps started with launch_app: state, port, URL and uptime.", {},
      risk="low", category="devtools")
def running_apps(ctx=None) -> str:
    return _json(devtools.list_apps()) if devtools.list_apps() else "no launched apps"


@tool("app_logs", "Read the recent output of an app started with launch_app.",
      {"id": {"type": "string"}, "tail": {"type": "integer"}}, ["id"], risk="low", category="devtools")
def app_logs(id: str, tail: int = 60, ctx=None) -> str:  # noqa: A002
    text = devtools.app_logs(id, tail)
    return text if text is not None else f"ERROR: no app {id}"


@tool("stop_app", "Stop an app started with launch_app, including any child processes.",
      {"id": {"type": "string"}}, ["id"], risk="medium", category="devtools")
def stop_app(id: str, ctx=None) -> str:  # noqa: A002
    try:
        return _json(devtools.stop(id))
    except KeyError:
        return f"ERROR: no app {id}"
