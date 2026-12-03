"""Configuration for the local Superagent.

Everything is driven by environment variables so the same code runs against
OpenAI, OpenRouter, Groq, vLLM, LM Studio or Ollama (any OpenAI-compatible
/chat/completions endpoint).
"""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _load_dotenv() -> None:
    """Minimal .env loader so the repo works without python-dotenv."""
    for candidate in (ROOT / ".env", ROOT / ".." / ".env"):
        if not candidate.is_file():
            continue
        for line in candidate.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


_load_dotenv()


class Config:
    def __init__(self) -> None:
        self.api_key = os.getenv("OPENAI_API_KEY", "").strip()
        self.base_url = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        self.model = os.getenv("MODEL", "gpt-4o-mini").strip()

        # Streaming is the default; set STREAM=false for providers that only
        # implement non-streamed tool calls.
        self.stream = _bool("STREAM", True)
        # With no key (or MOCK_LLM=1) the agent runs a scripted model so you can
        # exercise the loop, tools, scheduler and UI with zero credentials.
        self.mock = _bool("MOCK_LLM", False) or not self.api_key

        self.max_steps = int(os.getenv("MAX_STEPS", "12"))
        self.max_depth = int(os.getenv("MAX_DEPTH", "2"))
        self.max_history = int(os.getenv("MAX_HISTORY", "60"))
        self.shell_enabled = _bool("SHELL_ENABLED", True)
        self.shell_timeout = int(os.getenv("SHELL_TIMEOUT", "120"))

        self.agent_name = os.getenv("AGENT_NAME", "Superagent")
        self.owner_name = os.getenv("OWNER_NAME", "")
        self.persona = os.getenv("PERSONA", "").strip()

        # Tools a human must approve before they run (comma separated, empty disables).
        self.require_approval = {
            name.strip()
            for name in os.getenv("REQUIRE_APPROVAL", "run_shell,bash,entity_delete").split(",")
            if name.strip()
        }
        self.approval_timeout = int(os.getenv("APPROVAL_TIMEOUT", "300"))

        # Models this agent can route to, chosen per conversation.
        self.model_options = [
            name.strip() for name in os.getenv("MODEL_OPTIONS", self.model).split(",") if name.strip()
        ]

        # Published static sites are served from here.
        self.public_dir = Path(os.getenv("PUBLIC_DIR", str(ROOT / "public"))).resolve()
        self.image_model = os.getenv("IMAGE_MODEL", "gpt-image-1")

        # MCP servers to expose as tools.
        self.mcp_config = Path(os.getenv("MCP_CONFIG", str(ROOT / "mcp.json")))

        # Telegram channel (Bot API long polling; no public URL needed).
        self.telegram_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        self.telegram_api_base = os.getenv("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")

        self.workspace = Path(os.getenv("WORKSPACE", str(ROOT / "workspace"))).resolve()
        self.data_dir = Path(os.getenv("DATA_DIR", str(ROOT / "data"))).resolve()
        self.db_path = self.data_dir / "agent.db"
        self.skills_dir = ROOT / "app" / "skills"

        self.host = os.getenv("HOST", "127.0.0.1")
        self.port = int(os.getenv("PORT", "8000"))

        # Optional search providers (DuckDuckGo HTML scraping is the fallback).
        self.tavily_key = os.getenv("TAVILY_API_KEY", "").strip()
        self.brave_key = os.getenv("BRAVE_API_KEY", "").strip()

    def ensure_dirs(self) -> None:
        for path in (self.workspace, self.data_dir, self.public_dir):
            path.mkdir(parents=True, exist_ok=True)


cfg = Config()
cfg.ensure_dirs()
