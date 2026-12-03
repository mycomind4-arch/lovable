"""Proves the live-provider path works, including streamed tool-call deltas.

    python tests/provider_test.py

Starts a fake OpenAI-compatible provider, points the agent at it, and runs one
turn in streaming mode and one in non-streaming mode.
"""

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
APP_PORT = int(os.getenv("PROVIDER_TEST_PORT", "8124"))
FAKE_PORT = int(os.getenv("FAKE_PROVIDER_PORT", "8199"))
BASE = f"http://127.0.0.1:{APP_PORT}"


def wait_for(url: str, tries: int = 60) -> None:
    for _ in range(tries):
        try:
            requests.get(url, timeout=1)
            return
        except requests.RequestException:
            time.sleep(0.5)
    raise SystemExit(f"never came up: {url}")


def one_turn(stream: bool) -> tuple[list[str], str]:
    workdir = tempfile.mkdtemp(prefix="superagent-provider-")
    env = {
        **os.environ,
        "MOCK_LLM": "0",
        "STREAM": "true" if stream else "false",
        "OPENAI_API_KEY": "test-key",
        "OPENAI_BASE_URL": f"http://127.0.0.1:{FAKE_PORT}/v1",
        "MODEL": "fake-model",
        "PORT": str(APP_PORT),
        "DATA_DIR": str(Path(workdir) / "data"),
        "WORKSPACE": str(Path(workdir) / "workspace"),
    }
    app = subprocess.Popen([sys.executable, "-m", "app"], cwd=str(ROOT), env=env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    try:
        wait_for(f"{BASE}/api/health")
        health = requests.get(f"{BASE}/api/health", timeout=10).json()
        assert health["mock"] is False, "agent fell back to the mock model"

        tools: list[str] = []
        final = ""
        with requests.post(f"{BASE}/api/chat", json={"message": "hi"}, stream=True, timeout=90) as resp:
            event = None
            for raw in resp.iter_lines(decode_unicode=True):
                if not raw:
                    continue
                if raw.startswith("event:"):
                    event = raw[6:].strip()
                elif raw.startswith("data:"):
                    payload = json.loads(raw[5:].strip())
                    if event == "tool_start":
                        tools.append(payload["name"])
                    elif event == "final":
                        final = payload["text"]
        return tools, final
    finally:
        app.terminate()
        try:
            app.wait(timeout=10)
        except subprocess.TimeoutExpired:
            app.kill()


def main() -> int:
    fake = subprocess.Popen([sys.executable, "-m", "uvicorn", "tests.fake_provider:app",
                             "--port", str(FAKE_PORT), "--log-level", "warning"],
                            cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    failures: list[str] = []
    try:
        wait_for(f"http://127.0.0.1:{FAKE_PORT}/docs")
        for stream in (True, False):
            label = "streaming" if stream else "non-streaming"
            tools, final = one_turn(stream)
            print(f"{label}: tools={tools} final={final!r}")
            if tools != ["current_time"]:
                failures.append(f"{label}: tool call not assembled ({tools})")
            if "Fake provider finished." not in final:
                failures.append(f"{label}: final text wrong ({final!r})")
    finally:
        fake.terminate()
        try:
            fake.wait(timeout=10)
        except subprocess.TimeoutExpired:
            fake.kill()

    if failures:
        for failure in failures:
            print("FAIL", failure)
        return 1
    print("provider path ok in both modes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
