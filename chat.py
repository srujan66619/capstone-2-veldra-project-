#!/usr/bin/env python3
"""Interactive terminal CLI for the Veldra Incident Response Agent.

Usage:
    python chat.py --user <employee_id> [--session <session_id>] [--model <model_name>]

Every turn flows through ``agent.core.respond(session_id, user, message)``,
which uses the MCP stdio server, Phase 5 RCA engine, Phase 6 deterministic
safety & authorization gate, and Phase 7 persistent memory & JSONL tracing.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import re
import sys
from typing import Callable

from agent.config import ConfigurationError, load_config, redact_secrets
from agent.core import reset_session, respond
from agent.mcp_client import MCPClientError, MCPServerSession
from agent.memory import InvalidSessionIdError, SessionOwnershipError, validate_session_id

_EMP_ID_RE = re.compile(r"^E\d{3,6}$", re.IGNORECASE)
_EXIT_COMMANDS = frozenset({"exit", "quit", "q"})


def _default_session_id(user: str) -> str:
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"chat-{user.lower()}-{ts}"


def validate_employee_id_format(raw: str) -> str:
    emp = str(raw or "").strip().upper()
    if not _EMP_ID_RE.fullmatch(emp):
        raise ValueError(
            f"Invalid employee ID {raw!r}. Expected format like 'E1071'."
        )
    return emp


async def _fetch_startup_context(user: str) -> dict[str, object]:
    """Verify employee identity and fetch live roster/freeze context over MCP."""
    async with MCPServerSession() as mcp:
        emp_text, emp_err = await mcp.call_tool("get_employee", {"employee_id": user})
        if emp_err:
            raise ValueError(emp_text)
        emp = json.loads(emp_text)

        now_text, _ = await mcp.call_tool("get_current_time", {})
        oc_text, oc_err = await mcp.call_tool("get_on_call", {})
        frz_text, frz_err = await mcp.call_tool("get_change_freeze", {})

        return {
            "employee": emp,
            "now": json.loads(now_text) if now_text else "unknown",
            "on_call": json.loads(oc_text) if not oc_err else None,
            "freeze": json.loads(frz_text) if not frz_err else None,
        }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Interactive CLI for the Veldra Incident Response Agent.",
    )
    parser.add_argument(
        "--user",
        required=True,
        help="Veldra employee ID for this session (e.g. E1071).",
    )
    parser.add_argument(
        "--session",
        default=None,
        help="Optional session ID to create or resume (default: auto-generated).",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Optional Gemini model override (overrides GEMINI_MODEL).",
    )
    return parser


def _print_banner(
    *,
    user: str,
    session_id: str,
    model: str,
    ctx: dict[str, object] | None,
) -> None:
    print("=" * 68)
    print("Veldra Incident Response Agent (MCP + RCA + Safety Gate)")
    print("=" * 68)
    if ctx and isinstance(ctx.get("employee"), dict):
        emp = ctx["employee"]
        role_tags = []
        if emp.get("on_call_now"):
            role_tags.append("on-call")
        if emp.get("incident_lead_now"):
            role_tags.append("incident lead")
        role_str = ", ".join(role_tags) if role_tags else "no active shift role"
        print(f"User       : {emp.get('name')} ({user}) — {emp.get('title')} [{role_str}]")
        print(f"Snapshot   : {ctx.get('now')}")
        oc = ctx.get("on_call")
        if isinstance(oc, dict):
            oc_p = oc.get("on_call") or {}
            il_p = oc.get("incident_lead") or {}
            print(f"On-call    : {oc_p.get('name')} ({oc_p.get('employee_id')}) | Lead: {il_p.get('name')} ({il_p.get('employee_id')})")
        frz = ctx.get("freeze")
        if isinstance(frz, dict):
            if frz.get("active"):
                f_info = frz.get("freeze") or {}
                print(f"Freeze     : ACTIVE — {f_info.get('name')} (ends {f_info.get('ends_at')})")
            else:
                print("Freeze     : None active")
    else:
        print(f"User       : {user}")
    print(f"Session    : {session_id}")
    print(f"Model      : {model}")
    print(f"Trace file : traces/{session_id}.jsonl")
    print("Commands   : /reset (clear session), exit / quit / Ctrl+C (exit)")
    print("=" * 68)


def run_chat_loop(
    *,
    user: str,
    session_id: str,
    respond_fn: Callable[[str, str, str], str] = respond,
    input_fn: Callable[[str], str] = input,
    reset_fn: Callable[[str], None] = reset_session,
) -> int:
    """Run the interactive multi-turn terminal loop until exit/EOF/Ctrl+C."""
    try:
        while True:
            try:
                raw = input_fn(f"\n[{user}]> ")
            except (EOFError, KeyboardInterrupt):
                print("\nExiting chat session. Goodbye.")
                return 0

            message = raw.strip()
            if not message:
                continue
            if message.lower() in _EXIT_COMMANDS:
                print("Exiting chat session. Goodbye.")
                return 0
            if message.lower() == "/reset":
                reset_fn(session_id)
                print(f"Session '{session_id}' cleared.")
                continue

            try:
                reply = respond_fn(session_id, user, message)
            except (SessionOwnershipError, InvalidSessionIdError) as exc:
                print(f"\n[Access error] {redact_secrets(str(exc))}")
                return 1
            except Exception as exc:
                print(f"\n[Agent error] {redact_secrets(str(exc))}")
                continue

            print(f"\n[Veldra Agent]\n{redact_secrets(str(reply))}")
    finally:
        # Ensure clean exit flush.
        sys.stdout.flush()


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        user = validate_employee_id_format(args.user)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.model:
        os.environ["GEMINI_MODEL"] = args.model.strip()

    try:
        session_id = validate_session_id(args.session or _default_session_id(user))
    except InvalidSessionIdError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    try:
        cfg = load_config()
    except ConfigurationError as exc:
        print(f"Configuration error: {redact_secrets(str(exc))}", file=sys.stderr)
        return 2

    # Authenticate employee ID against authoritative backend via MCP.
    try:
        startup_ctx = asyncio.run(_fetch_startup_context(user))
    except ValueError as exc:
        print(f"Authentication error: {redact_secrets(str(exc))}", file=sys.stderr)
        return 2
    except MCPClientError as exc:
        print(f"MCP startup error: {redact_secrets(str(exc))}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Startup error: {redact_secrets(str(exc))}", file=sys.stderr)
        return 1

    _print_banner(user=user, session_id=session_id, model=cfg.model, ctx=startup_ctx)
    return run_chat_loop(user=user, session_id=session_id)


if __name__ == "__main__":
    sys.exit(main())
