"""Telegram channel: message the agent from your phone.

Uses the Bot API directly over long polling, so there is no public URL, no
webhook registration and no extra dependency. Each chat gets its own
conversation, and risky tools can be approved from the chat with
`/approve <id>` or `/deny <id>`.
"""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

from . import db
from .config import cfg

SCHEMA = """
CREATE TABLE IF NOT EXISTS channel_links (
  channel TEXT NOT NULL,
  external_key TEXT NOT NULL,
  conversation_id TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (channel, external_key)
)
"""

_ensured = False


def _ensure() -> None:
    global _ensured
    if not _ensured:
        db.execute(SCHEMA)
        _ensured = True


def _api(method: str, payload: dict, timeout: int = 60) -> dict:
    resp = requests.post(
        f"{cfg.telegram_api_base}/bot{cfg.telegram_token}/{method}",
        json=payload,
        timeout=timeout,
    )
    return resp.json()


def _conversation(chat_id) -> str:
    key = str(chat_id)
    row = db.query_one(
        "SELECT conversation_id FROM channel_links WHERE channel = 'telegram' AND external_key = ?", (key,)
    )
    if row:
        return row["conversation_id"]
    conversation = db.create_conversation(title=f"Telegram {key}")
    db.execute(
        "INSERT INTO channel_links (channel, external_key, conversation_id, created_at) VALUES (?,?,?,?)",
        ("telegram", key, conversation["id"], db.now()),
    )
    return conversation["id"]


def _handle(update: dict) -> None:
    from . import approvals
    from .agent import run_agent

    message = update.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    text = (message.get("text") or "").strip()
    if chat_id is None or not text:
        return

    if text.startswith(("/approve", "/deny")):
        parts = text.split()
        if len(parts) > 1:
            row = approvals.decide(parts[1], parts[0] == "/approve")
            note = f"{row['tool']}: {row['status']}" if row else "no such approval"
        else:
            note = "usage: /approve <id>"
        _api("sendMessage", {"chat_id": chat_id, "text": note})
        return

    if text in ("/start", "/help"):
        _api("sendMessage", {"chat_id": chat_id,
                             "text": "Send me a job. I have files, shell, web, memory, records and scheduled work."})
        return

    conversation_id = _conversation(chat_id)

    def emit(kind: str, data: dict) -> None:
        if kind == "approval":
            body = json.dumps(data["args"], default=str)[:300]
            _api("sendMessage", {"chat_id": chat_id, "text":
                                 f"Approval needed: {data['tool']}({body})\n"
                                 f"Reply /approve {data['id']} or /deny {data['id']}"})

    try:
        reply = run_agent(conversation_id, text, emit=emit, interactive=True)
    except Exception as exc:  # noqa: BLE001 - never kill the poller
        reply = f"Something failed: {type(exc).__name__}: {exc}"
    _api("sendMessage", {"chat_id": chat_id, "text": (reply or "(no answer)")[:3900]})


def _poll() -> None:
    offset = 0
    pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="tg")
    while True:
        try:
            resp = requests.get(
                f"{cfg.telegram_api_base}/bot{cfg.telegram_token}/getUpdates",
                params={"offset": offset, "timeout": 25},
                timeout=40,
            )
            for update in resp.json().get("result") or []:
                offset = max(offset, int(update.get("update_id", 0)) + 1)
                pool.submit(_handle, update)
        except Exception:  # noqa: BLE001 - network hiccups are normal
            time.sleep(3)


def start() -> bool:
    if not cfg.telegram_token:
        return False
    _ensure()
    threading.Thread(target=_poll, daemon=True, name="telegram-poll").start()
    return True
