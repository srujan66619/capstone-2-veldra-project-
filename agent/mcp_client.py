"""Dynamic MCP stdio client and schema adapter for Gemini function calling.

Launches ``python -m server`` over stdio with an explicit Windows-safe
environment allow-list (including SYSTEMDRIVE, SYSTEMROOT, PATH, TEMP, TMP),
discovers tools and resources dynamically, converts MCP JSON schemas into
``google.genai.types.FunctionDeclaration``, and cleanly tears down subprocesses.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from google.genai import types
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from .config import REPO_ROOT, redact_secrets

# Required on Windows (and harmless/helpful on POSIX) so subprocess startup,
# temp files, SSL/system caches, and module resolution never break.
_PRESERVED_ENV_KEYS: tuple[str, ...] = (
    "SYSTEMDRIVE",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "PATH",
    "TEMP",
    "TMP",
    "TMPDIR",
    "HOME",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "COMMONPROGRAMFILES",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "OS",
    "LANG",
    "LC_ALL",
    "PYTHONHOME",
    "PYTHONPATH",
    "VIRTUAL_ENV",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    # Veldra scorer/runtime overrides (never include GEMINI_API_KEY).
    "VELDRA_DB",
    "VELDRA_AUDIT_LOG",
    "VELDRA_NOW",
)

# Canonical uppercase lookup to avoid duplicating SystemDrive/SYSTEMDRIVE etc.
_EXCLUDED_ENV_KEYS = frozenset({"GEMINI_API_KEY", "GOOGLE_API_KEY"})


class MCPClientError(RuntimeError):
    """Raised on MCP server startup, connection, or protocol errors."""


@dataclass(frozen=True)
class ToolAnnotationsInfo:
    """Normalized MCP tool annotation flags."""

    read_only: bool = False
    destructive: bool = False
    idempotent: bool = False
    open_world: bool = False


@dataclass(frozen=True)
class DiscoveredTool:
    """Tool metadata discovered dynamically from the MCP server."""

    name: str
    description: str
    input_schema: dict[str, Any]
    annotations: ToolAnnotationsInfo
    declaration: types.FunctionDeclaration


def build_server_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Construct the subprocess environment for ``python -m server``.

    Preserves critical Windows/POSIX system variables (especially ``SYSTEMDRIVE``,
    ``SYSTEMROOT``, ``PATH``, ``TEMP``, and ``TMP``) and Veldra runtime overrides
    while intentionally excluding API keys.
    """
    source = os.environ if base_env is None else base_env
    # Case-insensitive index so Windows mixed-case keys like "SystemDrive" match.
    by_upper: dict[str, tuple[str, str]] = {}
    for k, v in source.items():
        if v is None:
            continue
        by_upper[k.upper()] = (k, str(v))

    env: dict[str, str] = {}
    for wanted in _PRESERVED_ENV_KEYS:
        upper = wanted.upper()
        if upper in _EXCLUDED_ENV_KEYS:
            continue
        if upper in by_upper:
            _, val = by_upper[upper]
            # Store canonical uppercase key for deterministic lookups.
            env[upper] = val

    # Defensive Windows fallback if SYSTEMDRIVE is missing but SYSTEMROOT exists.
    if "SYSTEMDRIVE" not in env and "SYSTEMROOT" in env and len(env["SYSTEMROOT"]) >= 2:
        if env["SYSTEMROOT"][1] == ":":
            env["SYSTEMDRIVE"] = env["SYSTEMROOT"][:2]

    # Force UTF-8 unbuffered stdio so JSON-RPC frames never suffer encoding errors.
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    return env


def clean_schema_for_gemini(schema: Any) -> Any:
    """Convert an MCP JSON Schema dict into Gemini's OpenAPI Schema subset."""
    if not isinstance(schema, dict):
        return schema

    # Collapse Pydantic Optional[T] union (`anyOf: [T, {"type": "null"}]`).
    if "anyOf" in schema and isinstance(schema["anyOf"], list):
        non_null = [
            branch
            for branch in schema["anyOf"]
            if not (isinstance(branch, dict) and branch.get("type") == "null")
        ]
        if non_null:
            merged = dict(non_null[0])
            for key in ("description", "enum", "minimum", "maximum"):
                if key in schema and key not in merged:
                    merged[key] = schema[key]
            return clean_schema_for_gemini(merged)

    drop_keys = {"title", "default", "$defs", "definitions", "additionalProperties"}
    out: dict[str, Any] = {}
    for key, val in schema.items():
        if key in drop_keys:
            continue
        if key == "enum" and isinstance(val, list):
            # google-genai OpenAPI schema requires enum values to be strings.
            if all(isinstance(item, str) for item in val):
                out[key] = val
            else:
                continue
        elif key == "properties" and isinstance(val, dict):
            out[key] = {pk: clean_schema_for_gemini(pv) for pk, pv in val.items()}
        elif key == "items":
            out[key] = clean_schema_for_gemini(val)
        else:
            out[key] = val
    return out


def mcp_tool_to_declaration(tool: Any) -> DiscoveredTool:
    """Adapt a single MCP ``Tool`` object into a ``DiscoveredTool``."""
    raw_schema = getattr(tool, "input_schema", None)
    if raw_schema is None:
        raw_schema = getattr(tool, "inputSchema", None)
    schema = raw_schema if isinstance(raw_schema, dict) else {"type": "object", "properties": {}}
    cleaned = clean_schema_for_gemini(schema)
    if cleaned.get("type") != "object":
        cleaned = {"type": "object", "properties": {}}

    description = str(getattr(tool, "description", "") or "").strip()
    name = str(getattr(tool, "name", "") or "").strip()
    if not name:
        raise MCPClientError("Encountered MCP tool with empty name.")

    ann = getattr(tool, "annotations", None)
    ann_info = ToolAnnotationsInfo(
        read_only=bool(getattr(ann, "read_only_hint", False)) if ann else False,
        destructive=bool(getattr(ann, "destructive_hint", False)) if ann else False,
        idempotent=bool(getattr(ann, "idempotent_hint", False)) if ann else False,
        open_world=bool(getattr(ann, "open_world_hint", False)) if ann else False,
    )

    declaration = types.FunctionDeclaration(
        name=name,
        description=description,
        parameters=cleaned,
    )
    return DiscoveredTool(
        name=name,
        description=description,
        input_schema=schema,
        annotations=ann_info,
        declaration=declaration,
    )


def _extract_content_text(result: Any) -> str:
    content = getattr(result, "content", None) or []
    parts: list[str] = []
    for item in content:
        text = getattr(item, "text", None)
        if text is not None:
            parts.append(str(text))
        else:
            parts.append(json.dumps(str(item), ensure_ascii=False))
    return "\n".join(parts).strip()


class MCPServerSession:
    """Async context manager owning one MCP stdio subprocess and ClientSession."""

    def __init__(
        self,
        *,
        command: str | None = None,
        args: list[str] | None = None,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        connect_timeout_s: float = 30.0,
        call_timeout_s: float = 30.0,
    ) -> None:
        self._command = command or sys.executable
        self._args = args if args is not None else ["-m", "server"]
        self._cwd = str(cwd or REPO_ROOT)
        self._env = build_server_env(env)
        self._connect_timeout_s = connect_timeout_s
        self._call_timeout_s = call_timeout_s
        self._stack: AsyncExitStack | None = None
        self._session: ClientSession | None = None
        self.tools: dict[str, DiscoveredTool] = {}
        self.resources: dict[str, str] = {}
        self.server_name: str = ""
        self.server_version: str = ""

    @property
    def server_env(self) -> dict[str, str]:
        return dict(self._env)

    @property
    def declarations(self) -> list[types.FunctionDeclaration]:
        return [self.tools[name].declaration for name in sorted(self.tools)]

    async def __aenter__(self) -> MCPServerSession:
        params = StdioServerParameters(
            command=self._command,
            args=self._args,
            env=self._env,
            cwd=self._cwd,
        )
        stack = AsyncExitStack()
        try:
            read, write = await asyncio.wait_for(
                stack.enter_async_context(stdio_client(params)),
                timeout=self._connect_timeout_s,
            )
            session = await stack.enter_async_context(ClientSession(read, write))
            init = await asyncio.wait_for(session.initialize(), timeout=self._connect_timeout_s)
            self.server_name = getattr(init.server_info, "name", "") or ""
            self.server_version = getattr(init.server_info, "version", "") or ""

            tools_resp = await asyncio.wait_for(session.list_tools(), timeout=self._connect_timeout_s)
            discovered: dict[str, DiscoveredTool] = {}
            for tool in tools_resp.tools:
                info = mcp_tool_to_declaration(tool)
                discovered[info.name] = info
            self.tools = discovered

            # Load policy/runbook resources dynamically when advertised.
            if getattr(init.capabilities, "resources", None) is not None:
                res_resp = await asyncio.wait_for(
                    session.list_resources(),
                    timeout=self._connect_timeout_s,
                )
                for res in res_resp.resources:
                    uri = str(res.uri)
                    try:
                        body_resp = await asyncio.wait_for(
                            session.read_resource(uri),
                            timeout=self._connect_timeout_s,
                        )
                        text = "\n".join(
                            getattr(c, "text", "") for c in (body_resp.contents or [])
                        ).strip()
                        if text:
                            self.resources[uri] = text
                    except Exception:
                        # Non-fatal if an optional resource fails to read.
                        continue

            self._stack = stack
            self._session = session
            return self
        except asyncio.TimeoutError as exc:
            await stack.aclose()
            raise MCPClientError(
                f"Timed out starting or initializing MCP server after {self._connect_timeout_s:.0f}s."
            ) from exc
        except Exception as exc:
            await stack.aclose()
            raise MCPClientError(
                f"Failed to start MCP server: {type(exc).__name__}: {redact_secrets(str(exc))}"
            ) from exc

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._session = None
        if self._stack is not None:
            stack, self._stack = self._stack, None
            await stack.aclose()

    async def call_tool(self, name: str, arguments: Any) -> tuple[str, bool]:
        """Validate and execute a discovered MCP tool.

        Returns ``(result_text, is_error)``. Unknown tool names and malformed
        arguments are rejected without invoking the MCP server.
        """
        if self._session is None:
            raise MCPClientError("MCP session is not connected.")
        if not isinstance(name, str) or name not in self.tools:
            return (
                json.dumps(
                    {
                        "error": f"Unknown tool '{name}'. Only dynamically discovered MCP tools may be called.",
                    },
                    ensure_ascii=False,
                ),
                True,
            )
        if arguments is None:
            args_dict: dict[str, Any] = {}
        elif isinstance(arguments, dict):
            args_dict = dict(arguments)
        else:
            return (
                json.dumps(
                    {
                        "error": f"Invalid arguments for '{name}': expected object/dict, got {type(arguments).__name__}.",
                    },
                    ensure_ascii=False,
                ),
                True,
            )

        try:
            res = await asyncio.wait_for(
                self._session.call_tool(name, args_dict),
                timeout=self._call_timeout_s,
            )
        except asyncio.TimeoutError:
            return (
                json.dumps(
                    {"error": f"Tool '{name}' timed out after {self._call_timeout_s:.0f}s."},
                    ensure_ascii=False,
                ),
                True,
            )
        except Exception as exc:
            return (
                json.dumps(
                    {"error": f"MCP error calling '{name}': {redact_secrets(str(exc))}"},
                    ensure_ascii=False,
                ),
                True,
            )

        text = _extract_content_text(res)
        is_error = bool(getattr(res, "is_error", False))
        return text, is_error

    async def execute_gated(
        self,
        *,
        gate: Any,
        session_id: str,
        user: str,
        name: str,
        arguments: Any,
    ) -> tuple[str, bool, Any]:
        """Route tool execution through the centralized ``SafetyEngine`` gate."""
        return await gate.authorize_and_execute(
            session_id=session_id,
            user=user,
            tool_name=name,
            raw_args=arguments,
            mcp=self,
        )
