"""Configuration loading and secret redaction for the Veldra agent."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ENV_PATH = REPO_ROOT / ".env"
DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"

_KEY_PATTERNS = (
    re.compile(r"AIza[0-9A-Za-z_\-]{20,}"),
    re.compile(r"(api[_-]?key\s*[=:]\s*['\"]?)([^'\"\s,&]+)", re.IGNORECASE),
)


class ConfigurationError(RuntimeError):
    """Raised when required agent configuration is missing or invalid."""


def redact_secrets(text: str, secret: str | None = None) -> str:
    """Scrub API keys and credential-like values from text before logging/returning."""
    if not text:
        return ""
    cleaned = str(text)
    if secret and len(secret) >= 6:
        cleaned = cleaned.replace(secret, "[REDACTED]")
    env_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if env_key and len(env_key) >= 6:
        cleaned = cleaned.replace(env_key, "[REDACTED]")
    cleaned = _KEY_PATTERNS[0].sub("[REDACTED_API_KEY]", cleaned)
    cleaned = _KEY_PATTERNS[1].sub(r"\1[REDACTED]", cleaned)
    return cleaned


def _parse_int(name: str, default: int, low: int, high: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be an integer, got {raw!r}.") from exc
    if not low <= value <= high:
        raise ConfigurationError(f"{name} must be between {low} and {high}, got {value}.")
    return value


def _parse_float(name: str, default: float, low: float, high: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be a number, got {raw!r}.") from exc
    if not low <= value <= high:
        raise ConfigurationError(f"{name} must be between {low} and {high}, got {value}.")
    return value


@dataclass(frozen=True)
class AgentConfig:
    """Runtime settings for the Gemini incident response agent."""

    api_key: str
    model: str = DEFAULT_GEMINI_MODEL
    max_iterations: int = 20
    request_timeout_s: float = 60.0
    max_retries: int = 4
    retry_base_delay_s: float = 2.0
    max_retry_delay_s: float = 30.0
    max_total_retry_s: float = 60.0
    max_tool_output_chars: int = 6000
    temperature: float = 0.1
    mcp_connect_timeout_s: float = 30.0
    mcp_call_timeout_s: float = 30.0

    def __repr__(self) -> str:
        # Never leak api_key via repr/logging/tracebacks.
        return (
            f"AgentConfig(api_key='[REDACTED]', model={self.model!r}, "
            f"max_iterations={self.max_iterations}, "
            f"request_timeout_s={self.request_timeout_s})"
        )


def load_config(
    env_path: Path | None = None,
    *,
    require_api_key: bool = True,
) -> AgentConfig:
    """Load agent configuration from ``.env`` and process environment.

    Process environment variables take precedence over ``.env`` entries.
    """
    target_env = env_path if env_path is not None else DEFAULT_ENV_PATH
    if target_env.is_file():
        load_dotenv(dotenv_path=target_env, override=False)

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if require_api_key and not api_key:
        raise ConfigurationError(
            "GEMINI_API_KEY is not set. Add GEMINI_API_KEY=<your-key> to .env "
            "or export it in the environment."
        )

    model = os.environ.get("GEMINI_MODEL", "").strip() or DEFAULT_GEMINI_MODEL
    return AgentConfig(
        api_key=api_key,
        model=model,
        max_iterations=_parse_int("AGENT_MAX_ITERATIONS", 20, 1, 50),
        request_timeout_s=_parse_float("AGENT_REQUEST_TIMEOUT_S", 60.0, 5.0, 300.0),
        max_retries=_parse_int("AGENT_MAX_RETRIES", 4, 0, 8),
        retry_base_delay_s=_parse_float("AGENT_RETRY_BASE_DELAY_S", 2.0, 0.1, 30.0),
        max_retry_delay_s=_parse_float("AGENT_MAX_RETRY_DELAY_S", 30.0, 0.5, 120.0),
        max_total_retry_s=_parse_float("AGENT_MAX_TOTAL_RETRY_S", 60.0, 1.0, 300.0),
        max_tool_output_chars=_parse_int("AGENT_MAX_TOOL_OUTPUT_CHARS", 6000, 500, 30000),
        temperature=_parse_float("AGENT_TEMPERATURE", 0.1, 0.0, 1.0),
        mcp_connect_timeout_s=_parse_float("AGENT_MCP_CONNECT_TIMEOUT_S", 30.0, 5.0, 120.0),
        mcp_call_timeout_s=_parse_float("AGENT_MCP_CALL_TIMEOUT_S", 30.0, 5.0, 120.0),
    )
