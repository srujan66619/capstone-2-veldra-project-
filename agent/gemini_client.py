"""Gemini API wrapper using the official ``google-genai`` (v3.x) SDK.

Handles API key configuration, request timeouts, bounded exponential backoff
with jitter, provider retry-delay hints, total retry budget, structured error
classification, retry callbacks for tracing, and secret-safe error reporting.

Model generation retries are strictly isolated from MCP tool execution so a
retry never repeats a backend mutation.
"""

from __future__ import annotations

import random
import re
import time
from typing import Any, Callable

from google import genai
from google.genai import errors, types

from .config import AgentConfig, redact_secrets

_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_RETRY_IN_RE = re.compile(r"retry\s+(?:in|after)\s+(\d+(?:\.\d+)?)\s*s", re.IGNORECASE)
_RETRY_DELAY_FIELD_RE = re.compile(r"retryDelay['\"]?\s*[:=]\s*['\"]?(\d+(?:\.\d+)?)s?", re.IGNORECASE)


class GeminiClientError(RuntimeError):
    """Secret-safe error raised when Gemini cannot satisfy a request."""

    def __init__(self, message: str, *, error_kind: str = "non_retryable", status_code: int | None = None) -> None:
        super().__init__(message)
        self.error_kind = error_kind
        self.status_code = status_code


def _extract_status_code(exc: Exception) -> int | None:
    for attr in ("code", "status_code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int):
            return val
    return None


def _parse_provider_retry_delay(exc: Exception, *, max_delay_s: float) -> float | None:
    """Extract provider retry-delay metadata (headers or error text) if present."""
    resp = getattr(exc, "response", None)
    headers = getattr(resp, "headers", None) if resp is not None else None
    if headers is not None:
        raw_hdr = headers.get("retry-after") or headers.get("Retry-After")
        if raw_hdr is not None:
            try:
                return max(0.0, min(float(raw_hdr), max_delay_s))
            except (TypeError, ValueError):
                pass
    msg = str(exc)
    for pattern in (_RETRY_IN_RE, _RETRY_DELAY_FIELD_RE):
        m = pattern.search(msg)
        if m:
            try:
                return max(0.0, min(float(m.group(1)), max_delay_s))
            except ValueError:
                pass
    return None


def classify_error(exc: Exception) -> tuple[str, bool, int | None]:
    """Return ``(error_kind, retryable, status_code)`` for a provider exception."""
    status = _extract_status_code(exc)
    msg = str(exc).lower()

    if status in (401, 403) or "api key not valid" in msg or "invalid api key" in msg:
        return "auth", False, status
    if status in (400, 404):
        return "invalid_request", False, status
    if status == 429 or "resource_exhausted" in msg or "rate limit" in msg or "too many requests" in msg:
        return "rate_limit", True, status
    if status in (500, 502, 503, 504) or isinstance(exc, errors.ServerError) or "temporarily unavailable" in msg:
        return "transient_server", True, status
    if isinstance(exc, TimeoutError) or "deadline exceeded" in msg or "timed out" in msg:
        return "timeout", True, status
    if isinstance(exc, (ConnectionError, OSError)):
        return "network", True, status
    return "non_retryable", False, status


class GeminiClient:
    """Thin resilient wrapper around ``google.genai.Client``."""

    def __init__(
        self,
        config: AgentConfig,
        *,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
        client: Any | None = None,
    ) -> None:
        self._config = config
        self._sleep = sleep_fn
        self._clock = clock_fn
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
        on_retry: Callable[[dict[str, Any]], None] | None = None,
    ) -> Any:
        """Call Gemini ``generate_content`` with bounded retry/backoff and budget."""
        tools = [types.Tool(function_declarations=declarations)] if declarations else None
        gen_config = types.GenerateContentConfig(
            system_instruction=system_instruction,
            tools=tools,
            temperature=self._config.temperature,
            # Disable auto function calling so MCP calls stay isolated from LLM retries
            # and always pass through SafetyEngine.
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )

        attempts = self._config.max_retries + 1
        budget_deadline = self._clock() + self._config.max_total_retry_s
        last_exc: Exception | None = None

        for attempt in range(attempts):
            try:
                response = self._client.models.generate_content(
                    model=self._config.model,
                    contents=contents,
                    config=gen_config,
                )
                if response is None:
                    raise GeminiClientError(
                        "Gemini returned an empty response object.",
                        error_kind="non_retryable",
                    )
                return response
            except GeminiClientError:
                raise
            except Exception as exc:
                last_exc = exc
                error_kind, retryable, status = classify_error(exc)
                safe_msg = redact_secrets(str(exc), self._config.api_key)

                # Permanent errors fail fast without retrying.
                if not retryable:
                    if error_kind == "auth":
                        raise GeminiClientError(
                            "Gemini authentication failed. Check GEMINI_API_KEY in .env.",
                            error_kind=error_kind,
                            status_code=status,
                        ) from None
                    raise GeminiClientError(
                        f"Gemini rejected request ({error_kind}"
                        + (f", HTTP {status}" if status else "")
                        + f"): {safe_msg}",
                        error_kind=error_kind,
                        status_code=status,
                    ) from None

                remaining_budget = budget_deadline - self._clock()
                if attempt < attempts - 1 and remaining_budget > 0:
                    provider_delay = _parse_provider_retry_delay(
                        exc, max_delay_s=self._config.max_retry_delay_s
                    )
                    if provider_delay is not None:
                        delay = provider_delay
                    else:
                        delay = min(
                            self._config.retry_base_delay_s * (2**attempt),
                            self._config.max_retry_delay_s,
                        )
                    delay = min(delay + random.uniform(0.0, 0.35), remaining_budget)
                    if on_retry is not None:
                        try:
                            on_retry({
                                "attempt": attempt + 1,
                                "max_retries": self._config.max_retries,
                                "delay_s": round(delay, 3),
                                "error_kind": error_kind,
                                "status_code": status,
                            })
                        except Exception:
                            pass
                    self._sleep(delay)
                    continue

                if error_kind == "rate_limit":
                    raise GeminiClientError(
                        "Gemini rate limit exceeded after retries. Please try again shortly.",
                        error_kind=error_kind,
                        status_code=status,
                    ) from None
                raise GeminiClientError(
                    f"Gemini API error ({error_kind}): {safe_msg}",
                    error_kind=error_kind,
                    status_code=status,
                ) from None

        raise GeminiClientError(
            f"Gemini request failed: {redact_secrets(str(last_exc), self._config.api_key)}",
            error_kind="non_retryable",
        )
