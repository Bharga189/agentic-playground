"""Environment/configuration loading (stdlib only, no python-dotenv)."""

from __future__ import annotations

import os
from pathlib import Path

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-4o-mini"


def load_dotenv(path: str | Path = ".env") -> None:
    """Load KEY=VALUE pairs from a .env file without overriding real env vars."""
    env_file = Path(path)
    if not env_file.is_file():
        return
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, value)


def get(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


class Settings:
    """Resolved runtime settings."""

    def __init__(self) -> None:
        load_dotenv()
        self.llm = (get("PIPELINE_LLM", "mock") or "mock").lower()
        self.model = get("LLM_MODEL", DEFAULT_MODEL) or DEFAULT_MODEL
        self.base_url = (get("OPENAI_BASE_URL", DEFAULT_BASE_URL) or DEFAULT_BASE_URL).rstrip("/")
        self.api_key = get("OPENAI_API_KEY", "") or ""
        self.tavily_key = get("TAVILY_API_KEY", "") or ""
        self.deploy_mode = (get("DEPLOY_MODE", "local") or "local").lower()
        self.deploy_command = get("DEPLOY_COMMAND", "") or ""
        self.max_attempts = int(get("MAX_ATTEMPTS", "3") or "3")

    def as_dict(self) -> dict[str, object]:
        """Settings safe to log (secrets redacted)."""
        return {
            "llm": self.llm,
            "model": self.model,
            "base_url": self.base_url,
            "api_key_set": bool(self.api_key),
            "search_api_key_set": bool(self.tavily_key),
            "deploy_mode": self.deploy_mode,
            "max_attempts": self.max_attempts,
        }
