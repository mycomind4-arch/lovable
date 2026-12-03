"""Configuration for the local Superagent.

Everything is driven by environment variables so the same code runs against
OpenAI, Anthropic, Gemini, OpenRouter, Groq, vLLM, LM Studio or Ollama.
"""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

RISK_LEVELS = ("low", "medium", "high")
MODES = ("auto", "ask", "plan")


def _bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def _csv(name: str, default: str = "") -> list[str]:
    return [item.strip() for item in os.getenv(name, default).split(",") if item.strip()]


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
        # --- model ---------------------------------------------------------
        self.api_key = os.getenv("OPENAI_API_KEY", "").strip()
        self.base_url = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        self.model = os.getenv("MODEL", "gpt-4o-mini").strip()

        # Explicit provider ("openai", "anthropic", "gemini") or auto-detect
        # from the model name.
        self.provider = os.getenv("PROVIDER", "auto").strip().lower()
        self.anthropic_key = os.getenv("ANTHROPIC_API_KEY", "").strip()
        self.anthropic_base = os.getenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com").rstrip("/")
        self.gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
        self.gemini_base = os.getenv("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com").rstrip("/")

        self.stream = _bool("STREAM", True)
        self.mock = _bool("MOCK_LLM", False) or not self.has_any_key()
        self.temperature = _float("TEMPERATURE", 0.3)
        self.max_output_tokens = _int("MAX_OUTPUT_TOKENS", 4096)
        self.llm_retries = _int("LLM_RETRIES", 3)
        self.llm_backoff = _float("LLM_BACKOFF", 1.5)

        # --- agent ---------------------------------------------------------
        self.max_steps = _int("MAX_STEPS", 24)
        self.max_depth = _int("MAX_DEPTH", 2)
        self.max_history = _int("MAX_HISTORY", 60)
        self.jobs_max_concurrent = _int("JOBS_MAX_CONCURRENT", 3)
        self.jobs_max_steps = _int("JOBS_MAX_STEPS", 60)
        self.shell_enabled = _bool("SHELL_ENABLED", True)
        self.shell_timeout = _int("SHELL_TIMEOUT", 120)

        self.agent_name = os.getenv("AGENT_NAME", "Superagent")
        self.owner_name = os.getenv("OWNER_NAME", "")
        self.persona = os.getenv("PERSONA", "").strip()
        self.agents_file = os.getenv("AGENTS_FILE", "AGENTS.md")

        # auto: run everything. ask: gate high-risk tools on a human.
        # plan: block every mutating tool and only produce a plan.
        self.mode = (os.getenv("AGENT_MODE", "ask").strip().lower() or "ask")
        if self.mode not in MODES:
            self.mode = "ask"

        # A tool needs approval when its name is listed, or when its risk level
        # is listed. Listing a risk level also covers tools added later, which
        # is what closes the "new shell-equivalent tool" hole.
        self.require_approval = set(_csv("REQUIRE_APPROVAL", "run_shell,bash,entity_delete"))
        self.gated_risks = {name.lower() for name in _csv("GATED_RISKS", "high") if name.lower() in RISK_LEVELS}
        self.approval_allow = set(_csv("APPROVAL_ALLOW"))
        self.approval_timeout = _int("APPROVAL_TIMEOUT", 300)

        self.model_options = _csv("MODEL_OPTIONS", self.model) or [self.model]

        # --- storage -------------------------------------------------------
        self.public_dir = Path(os.getenv("PUBLIC_DIR", str(ROOT / "public"))).resolve()
        self.image_model = os.getenv("IMAGE_MODEL", "gpt-image-1")
        self.mcp_config = Path(os.getenv("MCP_CONFIG", str(ROOT / "mcp.json")))
        self.workspace = Path(os.getenv("WORKSPACE", str(ROOT / "workspace"))).resolve()
        self.data_dir = Path(os.getenv("DATA_DIR", str(ROOT / "data"))).resolve()
        self.db_path = self.data_dir / "agent.db"
        self.skills_dir = ROOT / "app" / "skills"

        self.snapshots_enabled = _bool("SNAPSHOTS_ENABLED", True)
        self.snapshot_keep = _int("SNAPSHOT_KEEP", 50)
        self.snapshot_max_bytes = _int("SNAPSHOT_MAX_BYTES", 80_000_000)

        self.kb_max_chars = _int("KB_MAX_CHARS", 2_000_000)

        # --- channels ------------------------------------------------------
        self.telegram_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        self.telegram_api_base = os.getenv("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")

        # --- server and security -------------------------------------------
        self.host = os.getenv("HOST", "127.0.0.1")
        self.port = _int("PORT", 8000)
        self.api_token = os.getenv("API_TOKEN", "").strip()
        self.auth_required = _bool("AUTH_REQUIRED", bool(self.api_token))
        self.allowed_hosts = _csv("ALLOWED_HOSTS", "127.0.0.1,localhost,::1,[::1],testserver")
        self.rate_limit_per_min = _int("RATE_LIMIT_PER_MIN", 120)
        self.audit_enabled = _bool("AUDIT_ENABLED", True)
        self.cookie_secure = _bool("COOKIE_SECURE", False)
        self.cors_origins = _csv("CORS_ORIGINS")

        # --- integrations ---------------------------------------------------
        self.tavily_key = os.getenv("TAVILY_API_KEY", "").strip()
        self.brave_key = os.getenv("BRAVE_API_KEY", "").strip()
        self.github_token = os.getenv("GITHUB_TOKEN", "").strip()
        self.netlify_token = os.getenv("NETLIFY_TOKEN", "").strip()
        self.vercel_token = os.getenv("VERCEL_TOKEN", "").strip()
        self.node_bin = os.getenv("NODE_BIN", "npm")

        # Shell confinement. "auto" uses bwrap when it exists, else runs
        # unconfined but reports that honestly through `sandbox_status`.
        self.sandbox = os.getenv("SANDBOX", "auto").strip().lower()

    def has_any_key(self) -> bool:
        return bool(self.api_key or self.anthropic_key or self.gemini_key)

    def ensure_dirs(self) -> None:
        for path in (self.workspace, self.data_dir, self.public_dir,
                     self.data_dir / "snapshots"):
            path.mkdir(parents=True, exist_ok=True)


cfg = Config()
cfg.ensure_dirs()
