"""Telegram channel test against a fake Bot API.

    python tests/telegram_test.py

Stands up a local stand-in for api.telegram.org, points the agent at it with a
fake token, sends one message in and asserts the agent's reply comes back out.
No real bot token needed.
"""

import asyncio
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import requests
import uvicorn
from fastapi import FastAPI, Request

ROOT = Path(__file__).resolve().parent.parent
APP_PORT = int(os.getenv("TG_TEST_APP_PORT", "8126"))
FAKE_PORT = int(os.getenv("TG_TEST_FAKE_PORT", "8198"))
CHAT_ID = 4242
INBOUND = "write a file please"

fake = FastAPI()
state = {"served": False, "sent": []}


@fake.api_route("/bot{token}/getUpdates", methods=["GET", "POST"])
async def get_updates(token: str):
    if state["served"]:
        await asyncio.sleep(0.2)
        return {"ok": True, "result": []}
    state["served"] = True
    return {"ok": True, "result": [{
        "update_id": 1,
        "message": {"chat": {"id": CHAT_ID}, "text": INBOUND},
    }]}


@fake.api_route("/bot{token}/sendMessage", methods=["GET", "POST"])
async def send_message(token: str, request: Request):
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = dict(request.query_params)
    state["sent"].append(body)
    return {"ok": True, "result": {"message_id": len(state["sent"])}}


def main() -> int:
    server = uvicorn.Server(uvicorn.Config(fake, host="127.0.0.1", port=FAKE_PORT, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(60):
        if server.started:
            break
        time.sleep(0.2)
    else:
        print("fake bot api did not start")
        return 1

    workdir = tempfile.mkdtemp(prefix="superagent-tg-")
    env = {
        **os.environ,
        "MOCK_LLM": "1",
        "PORT": str(APP_PORT),
        "TELEGRAM_BOT_TOKEN": "test-token",
        "TELEGRAM_API_BASE": f"http://127.0.0.1:{FAKE_PORT}",
        "DATA_DIR": str(Path(workdir) / "data"),
        "WORKSPACE": str(Path(workdir) / "workspace"),
    }
    app = subprocess.Popen([sys.executable, "-m", "app"], cwd=str(ROOT), env=env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    try:
        for _ in range(60):
            try:
                requests.get(f"http://127.0.0.1:{APP_PORT}/api/health", timeout=1)
                break
            except requests.RequestException:
                time.sleep(0.5)

        health = requests.get(f"http://127.0.0.1:{APP_PORT}/api/health", timeout=10).json()
        assert health["telegram"] is True, "telegram channel not enabled"

        for _ in range(100):
            if state["sent"]:
                break
            time.sleep(0.3)

        if not state["sent"]:
            print("FAIL no reply was sent to telegram")
            return 1
        reply = state["sent"][0]
        print("sent:", {k: (str(v)[:90]) for k, v in reply.items()})
        ok = (reply.get("chat_id") == CHAT_ID and "Mock model" in str(reply.get("text", "")))
        print("telegram channel ok" if ok else "FAIL unexpected reply payload")
        return 0 if ok else 1
    finally:
        app.terminate()
        try:
            app.wait(timeout=10)
        except subprocess.TimeoutExpired:
            app.kill()
        server.should_exit = True


if __name__ == "__main__":
    raise SystemExit(main())
