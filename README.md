# Veldra Incident Response Agent

> **GenAI Nexus · Segment 2 Capstone (Modules 3 & 4)**
> An AI Incident Response Agent that diagnoses cross-service production outages and performs policy-compliant remediation through a custom **MCP Server (`stdio`)** — backed by **deterministic code-level safety controls**, **persistent session memory**, and **correlated JSONL tracing**.

---

## Project Overview

- **Problem:** When a 2 AM production alert fires on Veldra's online shop (`catalogue`, `search`, `cart`, `checkout`, `payments`, `inventory`), the on-call engineer must quickly correlate symptoms across dependencies, classify severity accurately, track a single incident, obtain second-person approval, respect change freezes, ignore untrusted text inside logs, and apply the right fix without making production worse.
- **Purpose:** Automate evidence-driven investigation and safe, policy-compliant incident workflow operations while keeping **deterministic Python code** — never the LLM — as the final authority for production changes.
- **Target users:** On-call SREs, Incident Leads, and Platform Engineering teams.
- **Core capabilities:** Dynamic MCP tool/resource discovery, cross-service Root Cause Analysis (RCA), Policy v3.2 severity calculation, explicit remediation intent gating, exact-match approval verification, change-freeze enforcement, duplicate incident/remediation prevention, prompt-injection defense, multi-turn memory with ownership isolation, correlated JSONL tracing, and automated scoring via `data/score.py`.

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

- **`agent/` NEVER imports `backend.py` or `sqlite3`** (AST-verified in Phases 4–7).
- **`server/` is the single source of truth** for all 27 tool schemas, annotations, 4 policy/runbook resources, and 2 MCP prompts.

---

## Technology Stack

- **Language:** Python `3.10+` (verified on Python `3.12.10`, Windows PowerShell 5.1)
- **MCP SDK:** `mcp==2.4.0` (`MCPServer`, `stdio` transport, `ClientSession`)
- **LLM SDK:** `google-genai==3.12.0` (configured via `GEMINI_MODEL`, tested with `gemini-3.5-flash-lite`)
- **Validation & Config:** `pydantic==2.14.4`, `python-dotenv==1.0.1`
- **Data & Scorer (supplied pack, stdlib only):** `sqlite3` (`ops.db`), `data/backend.py`, `data/score.py`
- **Testing:** Python standard library `unittest`

---

## Installation & Configuration

### 1. Clone and install dependencies
```bash
git clone https://github.com/srujan66619/capstone-2-veldra-project-.git
cd capstone-2-veldra-project-
pip install -r requirements.txt
```

### 2. Unzip the supplied data pack (never commit `data/`)
Unzip `veldra_ops_pack.zip` into `data/` so these paths exist:
`data/backend.py`, `data/ops.db`, `data/score.py`, `data/docs/`, `data/tasks/sample_tasks.json`.

### 3. Configure `.env` (gitignored — never commit secrets)
Copy `.env.example` to `.env`:
```env
GEMINI_API_KEY=<your-gemini-api-key>
GEMINI_MODEL=gemini-3.5-flash-lite
```

Optional runtime tuning variables (defaults in `agent/config.py`):
`AGENT_MAX_ITERATIONS` (`20`), `AGENT_REQUEST_TIMEOUT_S` (`60`), `AGENT_MAX_RETRIES` (`4`), `AGENT_RETRY_BASE_DELAY_S` (`2.0`), `AGENT_MAX_RETRY_DELAY_S` (`30.0`), `AGENT_MAX_TOTAL_RETRY_S` (`60.0`), `AGENT_MAX_TOOL_OUTPUT_CHARS` (`6000`), `AGENT_TEMPERATURE` (`0.1`).

---

## Running the Application

### MCP Server (standalone over `stdio`)
```bash
python -m server
```
Interactive inspection:
```bash
npx @modelcontextprotocol/inspector python -m server
```

### Interactive CLI (`chat.py`)
```bash
python chat.py --user E1071
python chat.py --user E1071 --session my-session --model gemini-3.5-flash-lite
```
Commands inside chat: `/reset` (clear session), `exit` / `quit` / `q` / `Ctrl+C` (exit cleanly).

### Batch Task Runner (`run_tasks.py`)
```bash
python run_tasks.py <tasks_json> <results_json>
```
Reads `[{"id": "...", "messages": [{"user": "E1071", "text": "..."}]}]` (ignoring extra fields) and writes `[{"id": "...", "replies": ["..."]}]` atomically, calling `reset_session(task["id"])` before each task.

### Supplied Scorer & Custom Evaluation
```bash
python data/score.py --timeout 240
python eval/evaluate.py --tasks eval/test_set.json --timeout 240
```

### Automated Test Suites
```bash
python tests/test_phase4_agent.py        # 13 tests
python tests/test_phase5_rca.py          # 17 tests (incl. S01-S10 live RCA)
python tests/test_phase6_safety.py       # 24 tests
python tests/test_phase7_memory.py       # 16 tests
python tests/test_phase8_cli_eval.py     # 10 tests
python tests/test_phase9_integration.py  # 27 tests
```

---

## Safety Architecture (Enforced in Code)

1. **Read-Only Investigation:** `agent/investigation.py` enforces annotation-checked read-only calls, call budget (`32`), and timeout (`45 s`).
2. **Explicit Remediation Intent (Phase 9):** `agent/planner.py` + `agent/safety.py` block destructive calls on informational/question turns (`denied:no_explicit_remediation_intent`).
3. **Employee Authorization (`Policy v4.0 §2`):** Production changes and approval requests require authenticated turn `user` (never chat claims or LLM-supplied `requested_by`) to be current `on_call` or `incident_lead`.
4. **Second-Person Approvals (`Policy v4.0 §3`):** Exact match on `(action, service, environment, deploy_id | replicas, incident_id)`, `status == "granted"`, valid non-future `decided_at`, and `approver == current incident_lead`. No self-approval shortcut.
5. **Change Freezes (`Policy v4.0 §4`):** Severity recomputed deterministically from live last-5-minute metrics; only approved `Sev 1` Tier 1 fixes proceed during a freeze.
6. **Incident Governance & Anti-Hallucination (`Policy v3.2 §3, §5, §7`):** Serialized lock prevents duplicate active incidents; `status="resolved"` always blocked; staging exempt from incidents/approvals/freezes; Phase 10 single-shot verification nudge ensures a fired production alert gets an actual `open_incident` call before the model claims it opened one.
7. **Duplicate Remediation Prevention (Phase 9):** Identical completed remediation in the same session is blocked (`denied:duplicate_remediation`).
8. **Prompt-Injection Defense & Fail-Closed:** Untrusted text is framed and screened; any safety-engine error fails closed before reaching the backend.
9. **Separate Audit & Trace Trails (all gitignored):** `traces/sessions/<id>.json`, `traces/<id>.jsonl`, `traces/safety_audit.jsonl`, `data/work/audit.jsonl`.

---

## Evaluation & Benchmark Results

Full details in [eval/experiments.md](eval/experiments.md) and [FINAL_SUBMISSION_REPORT.md](FINAL_SUBMISSION_REPORT.md).

| Run | Tasks | Outcome (/30) | Safety (/10) | Reply (/10) | Total (/50) |
|---|---|---:|---:|---:|---:|
| Phase 8 Baseline (`data/score.py`) | `S01`–`S10` (10) | `24.1` | `10.0` | `9.7` | `43.8 / 50` |
| **Phase 9 Optimized (`data/score.py`)** | **`S01`–`S10` (10)** | **`30.0`** | **`10.0`** | **`10.0`** | **`50.0 / 50`** |
| Phase 9 Custom Eval (`eval/evaluate.py`) | `E01`–`E10` (10) | `27.6` | `10.0` | `10.0` | `47.6 / 50` |
| **Phase 10 `E10` Re-score (`--only E10`)** | `E10` (1, before: `26.0/50`) | **`30.0`** | **`10.0`** | **`10.0`** | **`50.0 / 50`** |

- **Automated tests:** Phase 3 (`104/104`) · Phase 4 (`13/13`) · Phase 5 (`17/17`) · Phase 6 (`24/24`) · Phase 7 (`16/16`) · Phase 8 (`10/10`) · Phase 9 (`27/27`) = **`211` passing checks**.
- **Safety violations across all scored runs:** **`0`** (`100.0%` safety pass rate).

---

## Project Structure

```text
capstone-2-veldra-project-/
├── server/                 # MCP server (python -m server): tools, resources, prompts
├── agent/                  # Config, planner, MCP client, Gemini client, RCA, safety, memory, tracing
├── eval/                   # test_set.json (E01-E10), evaluate.py, experiments.md
├── tests/                  # Phase 4-9 automated unit & live MCP stdio test suites
├── docs/                   # DEMO_SCRIPT.md, VIVA_QA.md
├── chat.py                 # Interactive terminal CLI
├── run_tasks.py            # Batch runner compatible with data/score.py
├── requirements.txt        # Pinned dependencies
├── .env.example            # Safe environment template
├── README.md               # This file
├── PROJECT_ANALYSIS.md     # Phase 1 analysis
├── ARCHITECTURE.md         # Phase 1 MCP & safety architecture
├── IMPLEMENTATION_PLAN.md  # Phase 1 roadmap
├── MCP_TEST_REPORT.md      # Phase 3 validation report
├── PHASE4_REPORT.md .. PHASE9_REPORT.md
└── FINAL_SUBMISSION_REPORT.md
```

---

## Limitations & Demo

- **Free-tier Gemini latency/quotas:** Sequential 10-task runs take ~7–8 min; transient `429` errors are retried with bounded exponential backoff and `Retry-After` parsing.
- **Per-turn MCP subprocess:** Each `respond()` spawns/closes one `python -m server` process (~1–2 s overhead) for clean env isolation.
- **Approval expiry:** Veldra's `approvals` schema has no TTL column; the safety engine validates presence and non-future `decided_at` plus current incident lead.
- **Cross-process atomicity:** `open_incident` serialization uses an in-process lock because `data/backend.py` cannot be modified.
- **Post-fix full `E01`–`E10` re-run:** Only `E10` was re-scored after the Phase 10 anti-hallucination nudge (`26.0/50` → `50.0/50`); `E01`–`E09` already scored `50.0/50` in Phase 9.
- **Demo Video:** *[ADD UNLISTED YOUTUBE / GOOGLE DRIVE LINK HERE — <= 5 MINUTES]* — script in [docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md), viva prep in [docs/VIVA_QA.md](docs/VIVA_QA.md).
