"""Structured JSONL distributed tracing with request-level correlation.

All writes are thread-safe, fail-safe (trace I/O failures never crash incident
response), and recursively redact secrets and credential-like fields.
"""

from __future__ import annotations

import datetime as dt
import json
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import REPO_ROOT, redact_secrets
from .memory import validate_session_id

DEFAULT_TRACES_DIR = REPO_ROOT / "traces"

_SENSITIVE_KEY_TOKENS = ("api_key", "apikey", "password", "secret", "token", "authorization", "credential")

# Standard event types used across the agent lifecycle.
EVENT_TYPES = frozenset({
    "session.started",
    "agent.request.received",
    "agent.plan.created",
    "rca.started",
    "rca.completed",
    "mcp.tool.called",
    "mcp.tool.completed",
    "safety.check.completed",
    "approval.required",
    "agent.response.completed",
    "gemini.retry",
    "agent.error",
})


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def redact_structure(value: Any, *, max_str_len: int = 500) -> Any:
    """Recursively redact secrets/keys and cap string lengths for lean traces."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        scrubbed = redact_secrets(value)
        if len(scrubbed) > max_str_len:
            return scrubbed[:max_str_len] + f"...[+{len(scrubbed) - max_str_len} chars]"
        return scrubbed
    if isinstance(value, (list, tuple)):
        return [redact_structure(v, max_str_len=max_str_len) for v in value[:20]]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            ks = str(k)
            if any(tok in ks.lower() for tok in _SENSITIVE_KEY_TOKENS):
                out[ks] = "[REDACTED]"
            else:
                out[ks] = redact_structure(v, max_str_len=max_str_len)
        return out
    return redact_secrets(str(value))[:max_str_len]


def summarize_result(text: str, *, is_error: bool = False) -> str:
    """Produce a compact, redacted trace summary without dumping raw log blobs."""
    if not text:
        return "empty"
    if is_error:
        return f"error: {redact_secrets(text)[:220]}"
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return f"text({len(text)} chars)"
    if isinstance(parsed, list):
        return f"list({len(parsed)} items)"
    if isinstance(parsed, dict):
        keys = [
            k for k in ("incident_id", "alert_id", "deploy_id", "approval_id", "status", "active", "service", "environment", "action")
            if k in parsed
        ]
        summary_pairs = ", ".join(f"{k}={parsed[k]}" for k in keys[:6])
        return f"dict({summary_pairs or f'{len(parsed)} keys'})"
    return f"scalar({redact_secrets(str(parsed))[:80]})"


class TraceLogger:
    """Append-only, thread-safe, fail-safe JSONL trace writer per session."""

    def __init__(self, traces_dir: Path | None = None) -> None:
        self.traces_dir = traces_dir if traces_dir is not None else DEFAULT_TRACES_DIR
        self._lock = threading.Lock()

    def trace_path(self, session_id: str) -> Path:
        sid = validate_session_id(session_id)
        return self.traces_dir / f"{sid}.jsonl"

    def emit(
        self,
        *,
        event: str,
        session_id: str,
        employee_id: str,
        request_id: str,
        **fields: Any,
    ) -> dict[str, Any] | None:
        """Append one structured JSONL event. Returns None on I/O failure (fail-safe)."""
        record: dict[str, Any] = {
            "timestamp": _utc_now_iso(),
            "event": str(event),
            "session_id": str(session_id),
            "employee_id": redact_secrets(str(employee_id)),
            "request_id": str(request_id),
        }
        for key, val in fields.items():
            record[key] = redact_structure(val)

        line = json.dumps(record, ensure_ascii=False)
        with self._lock:
            try:
                path = self.trace_path(session_id)
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
                return record
            except Exception:
                return None

    def read_events(self, session_id: str) -> list[dict[str, Any]]:
        """Read all valid JSONL trace events for a session."""
        path = self.trace_path(session_id)
        if not path.is_file():
            return []
        events: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return events


@dataclass
class TraceContext:
    """Correlates every nested event for a single ``respond()`` request."""

    session_id: str
    employee_id: str
    tracer: TraceLogger
    model: str | None = None
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])

    def emit(self, event: str, **fields: Any) -> dict[str, Any] | None:
        if self.model and "model" not in fields and event in ("agent.request.received", "agent.response.completed", "agent.error"):
            fields["model"] = self.model
        return self.tracer.emit(
            event=event,
            session_id=self.session_id,
            employee_id=self.employee_id,
            request_id=self.request_id,
            **fields,
        )
