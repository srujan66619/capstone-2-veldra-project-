"""Gemini API wrapper using the official ``google-genai`` (v3.x) SDK.

Handles API key configuration, request timeouts, exponential backoff for
rate limits / transient server errors, and secret-safe error reporting.
"""

from __future__ import annotations

import random
import time
from typing import Any, Callable

from google import genai
from google.genai import errors, types

from .config import AgentConfig, redact_secrets

_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


class GeminiClientError(RuntimeError):
    """Secret-safe error raised when Gemini cannot satisfy a request."""


def _extract_status_code(exc: Exception) -> int | None:
    for attr in ("code", "status_code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int):
            return val
    return None


def _is_retryable(exc: Exception) -> bool:
    code = _extract_status_code(exc)
    if code in _RETRYABLE_STATUS_CODES:
        return True
    if isinstance(exc, errors.ServerError):
        return True
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return True
    msg = str(exc).lower()
    if any(tok in msg for tok in ("resource_exhausted", "rate limit", "too many requests", "temporarily unavailable", "deadline exceeded")):
        return True
    return False


class GeminiClient:
    """Thin resilient wrapper around ``google.genai.Client``."""

    def __init__(
        self,
        config: AgentConfig,
        *,
        sleep_fn: Callable[[float], None] = time.sleep,
        client: Any | None = None,
    ) -> None:
        self._config = config
        self._sleep = sleep_fn
        if client is not None:
            self._client = client
        else:
            timeout_ms = int(config.request_timeout_s * 1000)
            self._client = genai.Client(
                api_key=config.api_key,
                http_options=types.HttpOptions(timeout=timeout_ms),
            )

    @property
    def model(self) -> str:
        return self._config.model

    def generate(
        self,
        *,
        contents: list[types.Content],
        system_instruction: str,
        declarations: list[types.FunctionDeclaration],
    ) -> Any:
        """Call Gemini ``generate_content`` with bounded retry/backoff."""
        tools = [types.Tool(function_declarations=declarations)] if declarations else None
        gen_config = types.GenerateContentConfig(
            system_instruction=system_instruction,
            tools=tools,
            temperature=self._config.temperature,
            # We run the tool loop ourselves so MCP calls pass through validation & future safety gates.
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )

        attempts = self._config.max_retries + 1
        last_exc: Exception | None = None
        for attempt in range(attempts):
            try:
                response = self._client.models.generate_content(
                    model=self._config.model,
                    contents=contents,
                    config=gen_config,
                )
                if response is None:
                    raise GeminiClientError("Gemini returned an empty response object.")
                return response
            except GeminiClientError:
                raise
            except Exception as exc:
                last_exc = exc
                status = _extract_status_code(exc)
                safe_msg = redact_secrets(str(exc), self._config.api_key)

                # Fail fast on auth / bad-request errors.
                if status in (400, 401, 403, 404) and not _is_retryable(exc):
                    if status in (401, 403) or "api key" in safe_msg.lower():
                        raise GeminiClientError(
                            "Gemini authentication failed. Check GEMINI_API_KEY in .env."
                        ) from None
                    raise GeminiClientError(
                        f"Gemini rejected request (HTTP {status}): {safe_msg}"
                    ) from None

                if attempt < attempts - 1 and _is_retryable(exc):
                    delay = self._config.retry_base_delay_s * (2**attempt)
                    delay += random.uniform(0.0, 0.35)
                    self._sleep(delay)
                    continue

                if status == 429:
                    raise GeminiClientError(
                        "Gemini rate limit exceeded after retries. Please try again shortly."
                    ) from None
                raise GeminiClientError(
                    f"Gemini API error ({type(exc).__name__}): {safe_msg}"
                ) from None

        raise GeminiClientError(
            f"Gemini request failed: {redact_secrets(str(last_exc), self._config.api_key)}"
        )
