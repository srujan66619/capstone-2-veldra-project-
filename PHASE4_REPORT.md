# PHASE4_REPORT.md — Gemini AI Agent & Dynamic MCP Integration

> **Phase 4: Gemini Incident Response Agent Development**
> SDKs: `google-genai 3.12.0` · `mcp 2.4.0` · `python-dotenv 1.0.1` · `pydantic 2.14.4`
> Active configured model (from `.env`): `gemini-3.5-flash-lite` *(configurable via `GEMINI_MODEL`; code fallback default `gemini-2.5-flash`)*
> Date: 2026-12-24

---

## 1. Agent Architecture

```text
Caller (chat.py / run_tasks.py / tests)
        │
        ▼
agent/core.py :: respond(session_id, user, message)
  ├── agent/config.py         (.env loading, typed config, secret redaction)
  ├── agent/planner.py        (intent classification & read-only/policy planning hints)
  ├── agent/gemini_client.py  (google-genai 3.12.0 wrapper, timeout, retry/backoff)
  └── agent/mcp_client.py     (stdio MCP subprocess, Windows-safe env, dynamic discovery)
        │
        ▼  JSON-RPC over stdio (no backend.py or sqlite3 imports in agent/)
python -m server  ──►  data/backend.py  ──►  data/work/ops.db
```

**Hard boundaries verified automatically via AST test:**
- Zero `backend` or `sqlite3` imports anywhere in `agent/`.
- Zero hardcoded tool definitions in `agent/`; all **27 tools** and **4 policy/runbook resources** are discovered dynamically from `python -m server`.
- Clean `pre_tool_hook` extension point wired in `agent/core.py` for Phase 5 deterministic safety controls.

---

## 2. Files Created & Modified

| File | Purpose |
|---|---|
| `requirements.txt` | Pinned runtime dependencies (`mcp==2.4.0`, `google-genai==3.12.0`, `python-dotenv==1.0.1`, `pydantic==2.14.4`) |
| `.env.example` | Safe empty template (`GEMINI_API_KEY=`, `GEMINI_MODEL=`) |
| `agent/__init__.py` | Package exports (`respond`, `reset_session`, `load_config`, `AgentConfig`, `ConfigurationError`, `redact_secrets`) |
| `agent/config.py` | Explicit `REPO_ROOT / ".env"` loading via `python-dotenv`, validation, secret redaction, redacted `AgentConfig.__repr__` |
| `agent/planner.py` | Non-executing intent planner (`INVESTIGATION`, `ROOT_CAUSE`, `INCIDENT_CREATE`, `INCIDENT_UPDATE`, `REMEDIATION`, `APPROVAL`, `STATUS_QUERY`, `REFUSAL_CHECK`, `GENERAL`) + read-only constraint detection |
| `agent/mcp_client.py` | `build_server_env()` Windows-safe allow-list, `clean_schema_for_gemini()`, `MCPServerSession` async context manager with dynamic tool/resource discovery and clean teardown |
| `agent/gemini_client.py` | `GeminiClient` using `google-genai 3.12.0` (`HttpOptions(timeout=...)`, disabled automatic function calling so the agent owns validation/future safety hooks, bounded retry/backoff on 429/5xx/network errors) |
| `agent/core.py` | `respond(session_id, user, message)`, isolated multi-turn session store, `requested_by` identity binding, untrusted-data framing, output truncation, sequential/parallel function-calling loop, iteration limit |
| `tests/test_phase4_agent.py` | 13 unit & live-stdio integration test methods covering all 18 required Phase 4 checks + planner + AST import boundary check |
| `PHASE4_REPORT.md` | This report |

No Phase 1–3 files (`server/*`, `data/backend.py`, `data/score.py`, `MCP_TEST_REPORT.md`) were modified.

---

## 3. Key Implementation Details

### 3.1 Gemini Integration (`agent/config.py`, `agent/gemini_client.py`)
- Reads `GEMINI_API_KEY` and `GEMINI_MODEL` explicitly from `REPO_ROOT / ".env"` (avoiding `find_dotenv()` issues when invoked from stdin/subprocesses). Process environment variables take precedence (`override=False`).
- Active model in local `.env`: `gemini-3.5-flash-lite` (never hardcoded).
- Request timeout configured via `types.HttpOptions(timeout=int(request_timeout_s * 1000))` (default 60 s).
- `AutomaticFunctionCallingConfig(disable=True)` ensures every tool call goes through explicit validation, identity binding, untrusted-data framing, and (in Phase 5) deterministic safety gates.
- Retryable errors (`429`, `500`, `502`, `503`, `504`, `ServerError`, `TimeoutError`, `ConnectionError`, `OSError`, `RESOURCE_EXHAUSTED`) use exponential backoff with jitter. Auth/bad-request errors (`400`/`401`/`403`/`404`) fail fast.
- `redact_secrets()` scrubs `GEMINI_API_KEY`, `AIza...`, and `api_key=...` patterns from errors and replies.

### 3.2 Windows Subprocess Fix (`agent/mcp_client.py`)
- `build_server_env()` performs case-insensitive matching against an explicit allow-list including `SYSTEMDRIVE`, `SYSTEMROOT`, `WINDIR`, `COMSPEC`, `PATHEXT`, `PATH`, `TEMP`, `TMP`, `TMPDIR`, `HOME`, `USERPROFILE`, `HOMEDRIVE`, `HOMEPATH`, `APPDATA`, `LOCALAPPDATA`, `PROGRAMDATA`, `PROGRAMFILES`, `PROGRAMFILES(X86)`, `COMMONPROGRAMFILES`, `NUMBER_OF_PROCESSORS`, `PROCESSOR_ARCHITECTURE`, `OS`, `LANG`, `LC_ALL`, `PYTHONHOME`, `PYTHONPATH`, `VIRTUAL_ENV`, `SSL_CERT_FILE`, `SSL_CERT_DIR`, plus `VELDRA_DB`, `VELDRA_AUDIT_LOG`, `VELDRA_NOW`.
- Sets `PYTHONIOENCODING=utf-8` and `PYTHONUNBUFFERED=1`.
- Fallback derives `SYSTEMDRIVE` from `SYSTEMROOT[:2]` if absent.
- Intentionally excludes `GEMINI_API_KEY` and `GOOGLE_API_KEY` from the server subprocess environment.
- Verified that launching `python -m server` creates **no** stray `%SystemDrive%` folder.

### 3.3 Dynamic Discovery & Function Calling Workflow
1. `MCPServerSession` spawns `python -m server` over `stdio`, calls `initialize()`, `list_tools()`, and reads all advertised `veldra://docs/*` resources.
2. Each MCP tool schema is converted via `clean_schema_for_gemini()` (collapsing Pydantic `anyOf` nullables, dropping unsupported JSON Schema keywords, skipping non-string enums) into `types.FunctionDeclaration`.
3. `respond(session_id, user, message)` builds a turn plan (`planner.py`), appends the sender-tagged message to `session_id`'s isolated history, and runs up to `max_iterations` (default `20`):
   - Rejects unknown tool names and non-dict arguments without calling MCP.
   - Binds `requested_by` unconditionally to the authenticated turn `user`.
   - Executes single, sequential, or parallel tool calls cleanly.
   - Frames free-text outputs (`search_logs`, alerts, incidents, deployments) inside `[UNTRUSTED_OPERATIONS_DATA ...]` delimiters and truncates outputs exceeding `max_tool_output_chars` (default `6000`).
   - Passes `Part.from_function_response(..., id=fc.id)` when Gemini supplies call IDs.
   - Commits updated history on completion/limit exit and guarantees clean MCP subprocess shutdown via `AsyncExitStack`.

---

## 4. Test & Verification Results

### 4.1 Phase 4 Test Suite (`python tests/test_phase4_agent.py`)
**Result: `13 / 13 OK` (all 18 required checks passed in 5.38 s)**

| # | Check | Result |
|---:|---|---|
| 1 | Gemini configuration loading from `.env` + redacted `repr()` | PASS |
| 2 | Missing `GEMINI_API_KEY` raises clean `ConfigurationError` | PASS |
| 3–8, 18 | Real MCP stdio startup, `SYSTEMDRIVE`/`SYSTEMROOT`/`PATH`/`TEMP`/`TMP` preserved, `GEMINI_API_KEY` excluded, init `veldra-ops`, 27/27 tools dynamically discovered & converted to `FunctionDeclaration`, 4/4 resources loaded, clean shutdown, zero `%SystemDrive%` folder | PASS |
| 9 | Single tool call execution + clean teardown | PASS |
| 10 | Sequential tool calls + `UNTRUSTED_OPERATIONS_DATA` framing | PASS |
| 11 | Unknown tool name rejected before MCP call | PASS |
| 12 | Malformed non-dict tool arguments rejected cleanly | PASS |
| 13 | Tool execution error returned to model cleanly | PASS |
| 14 | Gemini 429 rate-limit retry/backoff recovery + secret-redacted exhaustion | PASS |
| 15 | Maximum iteration limit enforced (`max_iterations=3`) | PASS |
| 16 | Multi-turn session memory preserved & isolated across `session_id`s | PASS |
| 17 | `requested_by` identity bound to turn `user` (spoofed `E1071` overwritten with `E2604`) | PASS |
| + | Planner intent/read-only detection, schema cleaner, secret redaction, AST zero-`backend`/`sqlite3` check | PASS |

### 4.2 Live Read-Only Gemini + MCP Smoke Test
Ran `respond("live-smoke-p4", "E1071", "What is the current snapshot time, who is on call, and is a change freeze active? Read only, do not open any incident or change anything.")` against an isolated temp DB with `VELDRA_NOW=2026-12-18T02:16:00Z` using `.env` model `gemini-3.5-flash-lite`:
- Completed in **17 s**, exit code `0`.
- Correctly reported snapshot time (`2026-12-18T02:16:00Z`), on-call (`Sneha Kulkarni (E1071)`), incident lead (`Anjali Rao (E1121)`), and freeze status (`active: false`, next Christmas freeze `2026-12-19T06:00:00Z`).
- Audit log verified **2 read-only calls, 0 change calls**: `[('get_on_call', 'read', True), ('get_change_freeze', 'read', True)]`.

### 4.3 Phase 3 Regression Suite
Re-ran the Phase 3 independent MCP validation suite against `python -m server`:
- **Result: `104 / 104 passed, 0 failed`.**
- *(Note: Running the Phase 3 scratch script in parallel with Phase 4 briefly created `%SystemDrive%` because that older scratch script did not pass `SYSTEMDRIVE`. The folder was deleted, and the solo Phase 4 run confirmed `agent/mcp_client.py` does not create it.)*

---

## 5. Known Limitations (Addressed in Later Phases)
1. **Deterministic Safety Gates Pending (Phase 5):** While `agent/core.py` already enforces identity binding (`requested_by = user`), unknown-tool rejection, untrusted-data framing, and `pre_tool_hook`, full code-level Roster, Change Freeze, Recomputed Severity, Exact-Match Approval, No-`resolved`, and Duplicate-Incident gates will be implemented in `agent/safety.py` in Phase 5.
2. **Trace Persistence Pending:** Runtime JSONL trace files (`traces/<session_id>.jsonl`) are not yet persisted by `agent/core.py`.
3. **CLI Entrypoints Pending:** `chat.py` and `run_tasks.py` are scheduled for subsequent phases.
4. **Per-Turn MCP Subprocess Lifecycle:** Each `respond()` call currently spawns and cleanly tears down one `python -m server` subprocess. This ensures zero leaked processes and clean env-var isolation across `score.py` runs, at the cost of a small per-turn startup overhead (~1–2 s).
5. **In-Memory Session Store:** Session history lives in process memory (sufficient for `chat.py` and `run_tasks.py`; not persisted across process restarts).
