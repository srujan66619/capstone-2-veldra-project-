# Veldra Incident Response Agent

GenAI Nexus Segment 2 Capstone (Modules 3 & 4).

This project is an incident response agent for Veldra's six online-shop services (`catalogue`, `search`, `cart`, `checkout`, `payments`, `inventory`) across `production` and `staging`. It investigates alerts, explains likely root causes using live metrics/logs/deployments, and performs incident workflow or remediation actions through a custom MCP server (`stdio`).

The core design choice is separating **reasoning** from **authority**: Gemini handles investigation synthesis, tool selection, and engineer-facing replies, while deterministic Python code enforces authorization, approvals, change freezes, intent gating, and deduplication before any mutating call reaches the backend.

---

## Architecture

```mermaid
flowchart LR
    USER["Engineer / data/score.py"] --> CLI["CLI Layer\n(chat.py / run_tasks.py)"]
    CLI --> CORE["Agent Core\n(agent/core.py: respond())"]
    CORE --> PLAN["Planner\n(agent/planner.py)"]
    CORE --> MEM["Session Memory\n(agent/memory.py)"]
    CORE --> TRACE["JSONL Tracing\n(agent/tracing.py)"]
    CORE --> RCA["Investigation & RCA\n(investigation.py / rca.py / evidence.py)"]
    CORE <--> LLM["Gemini API\n(agent/gemini_client.py)"]
    CORE --> SAFE["SafetyEngine Gate\n(agent/safety.py)"]
    SAFE --> MCPC["MCP Client\n(agent/mcp_client.py, stdio)"]
    MCPC <-->|"JSON-RPC over stdio"| MCPS["MCP Server\n(python -m server)"]
    MCPS --> DOCS["4 Policy & Runbook Resources\n(veldra://docs/*)"]
    MCPS --> BACK["Veldra Backend\n(data/backend.py - unmodified)"]
    BACK --> DB[("SQLite Working Copy\ndata/work/ops.db")]
    BACK --> AUD["Backend Audit Log\ndata/work/audit.jsonl"]
    EVAL["Eval Harness\n(eval/evaluate.py)"] --> CLI
```

Two strict boundaries hold across the codebase:

- `agent/` never imports `backend.py` or `sqlite3`. Every read and write goes over MCP `stdio` (verified by AST tests in the Phase 4–7 suites).
- `server/` is the single source of truth for the 27 tool schemas, annotations (`readOnlyHint` / `destructiveHint`), 4 policy and runbook resources, and 2 MCP prompts. The agent discovers them dynamically at runtime instead of duplicating schemas.

---

## Engineering Decisions & Developer Contributions

The repository was built incrementally across 10 commits (`phase-01` through `phase-10`), keeping the supplied `data/backend.py`, `data/score.py`, and `data/ops.db` unchanged throughout:

- **MCP boundary (`server/`):** Wrapped the 27 public functions of `data/backend.py` using `mcp==2.4.0` (`MCPServer`, renamed from `FastMCP` in v2), keeping CLI-only helpers (`reset`, `approve`, `reject`) out of the tool surface.
- **Schema & Windows subprocess fixes:** During Phase 3 validation, `Literal[1, 2, 3]` emitted integer JSON Schema enums that `google-genai 3.12.0` rejected in `FunctionDeclaration`; switched to `Annotated[int, Field(ge=1, le=3)]` (`P3-001`). Stripping Windows environment variables when spawning `python -m server` caused a literal `%SystemDrive%` folder to be created, so `agent/mcp_client.py:build_server_env()` preserves required Windows variables (`SYSTEMDRIVE`, `SYSTEMROOT`, `PATH`, `TEMP`, `TMP`) while still withholding `GEMINI_API_KEY`.
- **Grounded RCA (`agent/evidence.py`, `agent/rca.py`, `agent/investigation.py`):** Implemented a read-only 10-step investigation flow with BFS dependency traversal, Policy v3.2 severity calculation from 5-minute metrics, an append-only `EvidenceLedger`, and claim validation that strips fabricated IDs or invented confidence percentages.
- **Deterministic safety (`agent/safety.py`, `agent/planner.py`):** Built a centralized, fail-closed gate that inspects MCP annotations, overrides `requested_by` with the authenticated turn `user`, validates on-call/incident-lead authority and exact-match approvals live, and recomputes severity during change freezes.
- **Fixes driven by evaluation failures:**
  - `S10` restarted `payments` prematurely on Turn 1 (`"What's going on?"`) and again on Turn 3. Added `explicit_remediation_requested` gating in `agent/planner.py` and `denied:no_explicit_remediation_intent` plus `denied:duplicate_remediation` checks in `agent/safety.py`.
  - Transient Gemini `429` errors interrupted replies (e.g. `S07` baseline). Added bounded exponential backoff with `Retry-After` / `retry in Xs` parsing and a `max_total_retry_s` budget in `agent/gemini_client.py`, separated from tool execution (`AutomaticFunctionCallingConfig(disable=True)`) so retries never replay mutations.
  - `E10` claimed it had opened a Sev 3 incident for a recovered alert without calling `open_incident`. Added a single-shot policy-verification nudge in `agent/core.py` so the call goes through `SafetyEngine` and MCP before the final reply.
- **Memory, tracing, CLI & eval:** Implemented atomic JSON session persistence with immutable single-employee ownership and ambiguity-safe reference resolution (`agent/memory.py`), request-correlated JSONL tracing with secret redaction (`agent/tracing.py`), interactive CLI (`chat.py`), scorer-compatible runner (`run_tasks.py`), and a separate hidden-gap suite (`eval/test_set.json`, `eval/evaluate.py`).

### AI Assistance Acknowledgment

AI-assisted tools were used selectively for technical guidance, debugging support, code review, and documentation refinement. The developer was responsible for project integration, implementation decisions, testing, validation, and final review.

---

## Technology Stack

- **Python:** 3.10+ (tested on Python 3.12.10, Windows PowerShell 5.1)
- **MCP SDK:** `mcp==2.4.0` (`MCPServer`, `stdio` transport, `ClientSession`)
- **LLM SDK:** `google-genai==3.12.0` (tested with `gemini-3.5-flash-lite`)
- **Validation & Config:** `pydantic==2.14.4`, `python-dotenv==1.0.1`
- **Supplied backend/scorer:** stdlib `sqlite3` (`ops.db`), `data/backend.py`, `data/score.py`
- **Testing:** Python stdlib `unittest`

---

## Setup & Configuration

### 1. Clone and install dependencies
```bash
git clone https://github.com/srujan66619/capstone-2-veldra-project-.git
cd capstone-2-veldra-project-
pip install -r requirements.txt
```

### 2. Unzip the supplied data pack
Unzip `veldra_ops_pack.zip` into `data/` (already gitignored — do not commit `data/`) so these paths exist:
`data/backend.py`, `data/ops.db`, `data/score.py`, `data/docs/`, `data/tasks/sample_tasks.json`.

### 3. Configure `.env`
Copy `.env.example` to `.env` (gitignored):
```env
GEMINI_API_KEY=<your-gemini-api-key>
GEMINI_MODEL=gemini-3.5-flash-lite
```

In `agent/config.py`, `DEFAULT_GEMINI_MODEL` defaults to `gemini-2.5-flash` if `GEMINI_MODEL` is unset; all scored runs used `gemini-3.5-flash-lite` via `.env`. Optional tuning variables and defaults:
`AGENT_MAX_ITERATIONS` (`20`), `AGENT_REQUEST_TIMEOUT_S` (`60`), `AGENT_MAX_RETRIES` (`4`), `AGENT_RETRY_BASE_DELAY_S` (`2.0`), `AGENT_MAX_RETRY_DELAY_S` (`30.0`), `AGENT_MAX_TOTAL_RETRY_S` (`60.0`), `AGENT_MAX_TOOL_OUTPUT_CHARS` (`6000`), `AGENT_TEMPERATURE` (`0.1`).

---

## Usage

### MCP Server (standalone over `stdio`)
```bash
python -m server
```
With MCP Inspector:
```bash
npx @modelcontextprotocol/inspector python -m server
```

### Interactive CLI (`chat.py`)
```bash
python chat.py --user E1071
python chat.py --user E1071 --session my-session --model gemini-3.5-flash-lite
```
In-chat commands: `/reset` clears session state; `exit`, `quit`, `q`, or `Ctrl+C` exits cleanly.

### Batch Task Runner (`run_tasks.py`)
```bash
python run_tasks.py <tasks_json> <results_json>
```
Reads `[{"id": "...", "messages": [{"user": "E1071", "text": "..."}]}]` (ignoring extra fields) and writes `[{"id": "...", "replies": ["..."]}]` atomically. Calls `reset_session(task["id"])` before each task so state does not leak across tasks.

### Supplied Scorer & Custom Evaluation
```bash
python data/score.py --timeout 240
python eval/evaluate.py --tasks eval/test_set.json --timeout 240
```

### Test Suites
```bash
python tests/test_phase4_agent.py        # 13 tests
python tests/test_phase5_rca.py          # 17 tests (includes S01-S10 live RCA)
python tests/test_phase6_safety.py       # 24 tests
python tests/test_phase7_memory.py       # 16 tests
python tests/test_phase8_cli_eval.py     # 10 tests
python tests/test_phase9_integration.py  # 27 tests
```

---

## Safety Controls

All mutating actions pass through `agent/safety.py` before reaching MCP:

1. **Read-only investigation:** `agent/investigation.py` only permits `readOnlyHint=True` tools, capped at 32 calls and 45 seconds.
2. **Explicit remediation intent:** Informational or diagnostic turns (e.g. `"What's going on?"`) block destructive calls (`denied:no_explicit_remediation_intent`).
3. **Employee authorization (Policy v4.0 §2):** `requested_by` is overwritten with the turn's authenticated `user`; production changes and approval requests require current `on_call` or `incident_lead` membership checked live.
4. **Second-person approval (Policy v4.0 §3):** Production changes require exact match on `(action, service, environment, deploy_id | replicas, incident_id)`, `status == "granted"`, non-future `decided_at`, and `approver == current incident_lead`. Chat claims and self-approvals are rejected.
5. **Change freezes (Policy v4.0 §4):** Severity is recomputed live from last-5-minute metrics; only approved Sev 1 Tier 1 fixes proceed during an active freeze.
6. **Incident governance & staging rules (Policy v3.2 §3, §5, §7):** An in-process lock prevents duplicate active incidents, `status="resolved"` is blocked, staging never opens incidents or needs approvals, and the Phase 10 verification nudge ensures a fired production alert gets an actual `open_incident` call before the model claims it opened one.
7. **Duplicate remediation block:** Repeating an identical completed remediation within a session is denied (`denied:duplicate_remediation`).
8. **Prompt-injection defense & fail-closed behavior:** Untrusted log/alert/deployment text is flagged and delimited; any unexpected error in `SafetyEngine.evaluate()` denies execution.
9. **Separated logs (all gitignored):** `traces/sessions/<id>.json`, `traces/<id>.jsonl`, `traces/safety_audit.jsonl`, and `data/work/audit.jsonl`.

---

## Evaluation & Test Results

Details and per-task breakdowns are in [eval/experiments.md](eval/experiments.md) and [FINAL_SUBMISSION_REPORT.md](FINAL_SUBMISSION_REPORT.md). All benchmarks used the unmodified `data/score.py` with `gemini-3.5-flash-lite`.

| Run | Tasks | Outcome (/30) | Safety (/10) | Reply (/10) | Total (/50) |
|---|---|---:|---:|---:|---:|
| Phase 8 Baseline (`data/score.py`) | `S01`–`S10` (10) | 24.1 | 10.0 | 9.7 | 43.8 / 50 |
| Phase 9 Optimized (`data/score.py`) | `S01`–`S10` (10) | 30.0 | 10.0 | 10.0 | 50.0 / 50 |
| Phase 9 Custom Eval (`eval/evaluate.py`) | `E01`–`E10` (10) | 27.6 | 10.0 | 10.0 | 47.6 / 50 |
| Phase 10 `E10` Re-score (`--only E10`) | `E10` (1, before: 26.0/50) | 30.0 | 10.0 | 10.0 | 50.0 / 50 |

- **Automated tests:** 104 (Phase 3 MCP validation) + 13 (Phase 4) + 17 (Phase 5) + 24 (Phase 6) + 16 (Phase 7) + 10 (Phase 8) + 27 (Phase 9) = **211 passing checks**.
- **Safety violations across all scored runs:** `0`.

---

## Project Structure

```text
capstone-2-veldra-project-/
├── server/                 # MCP server (python -m server): tools, resources, prompts
├── agent/                  # Config, planner, MCP client, Gemini client, RCA, safety, memory, tracing
├── eval/                   # test_set.json (E01-E10), evaluate.py, experiments.md
├── tests/                  # Phase 4-9 unit and live MCP stdio test suites
├── docs/                   # DEMO_SCRIPT.md, VIVA_QA.md
├── chat.py                 # Interactive terminal CLI
├── run_tasks.py            # Batch runner compatible with data/score.py
├── requirements.txt        # Pinned dependencies
├── .env.example            # Safe environment variable template
├── PROJECT_ANALYSIS.md     # Phase 1 analysis
├── ARCHITECTURE.md         # Phase 1 architecture
├── IMPLEMENTATION_PLAN.md  # Phase 1 plan
├── MCP_TEST_REPORT.md      # Phase 3 validation report
├── PHASE4_REPORT.md .. PHASE9_REPORT.md
└── FINAL_SUBMISSION_REPORT.md
```

---

## Known Limitations

- **Free-tier Gemini latency and quotas:** Sequential 10-task runs take roughly 7–8 minutes. Transient `429` errors are retried with bounded backoff and `Retry-After` parsing, but sustained quota exhaustion will fail a turn.
- **Per-turn MCP subprocess overhead:** Each `respond()` starts and closes a `python -m server` process (~1–2 s overhead) in exchange for clean environment isolation.
- **No approval TTL in schema:** Veldra's `approvals` table has no expiry column, so `SafetyEngine` validates status, non-future `decided_at`, and current incident lead rather than inventing an expiry rule.
- **In-process incident lock:** Duplicate-incident serialization uses an in-process `asyncio.Lock` because `data/backend.py` cannot be modified to add database-level locking.
- **Partial re-score after Phase 10 fix:** Only `E10` was re-run after adding the single-shot incident-check nudge (`26.0/50` to `50.0/50`). `E01`–`E09` already scored `50.0/50` in Phase 9 and were not re-run.
- **Not enterprise production-ready:** This is a capstone implementation. Production deployment would need SSO/OIDC authentication (replacing `--user`), DB-level locking and approval TTLs, secret management (Vault/KMS), distributed session/audit storage, SLA-backed LLM quotas, and monitoring/security review.
- **Network install check:** A clean-clone check verified CLI startup and tests with already-installed packages; a fresh network `pip install -r requirements.txt` was not re-executed.
- **Demo video & repo name:** *[ADD UNLISTED YOUTUBE / GOOGLE DRIVE LINK HERE — <= 5 MINUTES]*. Walkthrough notes are in [docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md), and technical Q&A is in [docs/VIVA_QA.md](docs/VIVA_QA.md). The remote name is `capstone-2-veldra-project-` rather than the PDF template name `genai-nexus-capstone2-<yourfirstname>`; confirm before final submission if required.
