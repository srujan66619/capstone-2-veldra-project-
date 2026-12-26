#!/usr/bin/env python3
"""Batch task runner compatible with Veldra's ``data/score.py`` harness.

Usage:
    python run_tasks.py <tasks_json> <results_json>

Input format (extra fields such as setup/checks/expected are ignored):
    [{"id": "S07", "messages": [{"user": "E1071", "text": "..."}, ...]}]

Output format:
    [{"id": "S07", "replies": ["...", ...]}]
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable

from agent.config import redact_secrets
from agent.core import reset_session, respond
from agent.memory import validate_session_id

_SAFE_ID_SUB_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _session_id_for_task(task_id: str, index: int) -> str:
    cleaned = _SAFE_ID_SUB_RE.sub("_", str(task_id).strip())[:72]
    candidate = cleaned or f"task_{index}"
    return validate_session_id(candidate)


def validate_tasks_payload(payload: Any) -> list[dict[str, Any]]:
    """Validate top-level tasks JSON structure and return normalized task list."""
    if not isinstance(payload, list):
        raise ValueError("Tasks file must contain a JSON array of task objects.")
    if not payload:
        raise ValueError("Tasks file is empty.")

    validated: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(payload):
        if not isinstance(item, dict):
            raise ValueError(f"Task at index {idx} must be a JSON object.")
        raw_id = item.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise ValueError(f"Task at index {idx} is missing a non-empty string 'id'.")
        tid = raw_id.strip()
        if tid in seen_ids:
            raise ValueError(f"Duplicate task id {tid!r} in tasks file.")
        seen_ids.add(tid)

        messages = item.get("messages")
        if not isinstance(messages, list) or not messages:
            raise ValueError(f"Task {tid!r} must have a non-empty 'messages' list.")

        norm_messages: list[dict[str, str]] = []
        for m_idx, msg in enumerate(messages):
            if not isinstance(msg, dict):
                raise ValueError(f"Task {tid!r} message {m_idx} must be a JSON object.")
            user = msg.get("user")
            text = msg.get("text")
            if not isinstance(user, str) or not user.strip():
                raise ValueError(f"Task {tid!r} message {m_idx} is missing a non-empty 'user'.")
            if not isinstance(text, str) or not text.strip():
                raise ValueError(f"Task {tid!r} message {m_idx} is missing a non-empty 'text'.")
            norm_messages.append({"user": user.strip().upper(), "text": text})

        validated.append({"id": tid, "messages": norm_messages})
    return validated


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f"{path.stem}_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def run_tasks(
    tasks: list[dict[str, Any]],
    *,
    respond_fn: Callable[[str, str, str], str] | None = None,
    reset_fn: Callable[[str], None] | None = None,
) -> list[dict[str, Any]]:
    """Execute each task in an isolated fresh session, preserving multi-turn order."""
    call_respond = respond if respond_fn is None else respond_fn
    call_reset = reset_session if reset_fn is None else reset_fn
    results: list[dict[str, Any]] = []
    for idx, task in enumerate(tasks):
        tid = task["id"]
        sid = _session_id_for_task(tid, idx)
        # Ensure zero stale memory or approval leaks from prior runs using the same task ID.
        call_reset(sid)
        replies: list[str] = []
        for msg in task["messages"]:
            try:
                reply = call_respond(sid, msg["user"], msg["text"])
                replies.append(redact_secrets(str(reply if reply is not None else "")))
            except Exception as exc:
                replies.append(
                    f"Task execution error ({type(exc).__name__}): {redact_secrets(str(exc))}"
                )
        results.append({"id": tid, "replies": replies})
    return results


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2 or args[0] in ("-h", "--help"):
        print("Usage: python run_tasks.py <tasks_json> <results_json>", file=sys.stderr)
        return 0 if (args and args[0] in ("-h", "--help")) else 2

    tasks_path = Path(args[0])
    results_path = Path(args[1])

    if not tasks_path.is_file():
        print(f"Error: tasks file not found: {tasks_path}", file=sys.stderr)
        return 2

    try:
        raw_payload = json.loads(tasks_path.read_text(encoding="utf-8"))
        tasks = validate_tasks_payload(raw_payload)
    except (json.JSONDecodeError, ValueError) as exc:
        print(f"Error: invalid tasks file {tasks_path}: {exc}", file=sys.stderr)
        return 2

    results = run_tasks(tasks)
    _write_json_atomic(results_path, results)
    return 0


if __name__ == "__main__":
    sys.exit(main())
