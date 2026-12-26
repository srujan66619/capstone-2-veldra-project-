# Veldra Incident Response Agent

GenAI Nexus · Segment 2 Capstone — AI Incident Response Agent powered by **Gemini (`google-genai`)**, a custom **MCP Server (`mcp 2.4.0`, stdio)**, an evidence-driven **Root Cause Analysis engine**, a deterministic **Safety & Authorization gate**, persistent **session memory**, and **correlated JSONL tracing**.

---

## Architecture

```text
Engineer / data/score.py
        │
        ▼
chat.py / run_tasks.py
        │
        ▼
agent/core.py :: respond(session_id, user, message)
  ├── agent/planner.py        (intent & read-only constraint hints)
  ├── agent/memory.py         (atomic JSON session persistence + reference resolution)
  ├── agent/tracing.py        (correlated JSONL traces + secret redaction)
  ├── agent/investigation.py  (10-step read-only RCA orchestrator)
  ├── agent/rca.py            (Policy v3.2 severity + cross-service correlation)
  ├── agent/evidence.py       (structured ledger + injection screening + validation)
  ├── agent/safety.py         (deterministic authorization, approval, freeze & dedup gate)
  ├── agent/gemini_client.py  (google-genai 3.12.0 wrapper with timeout & backoff)
  └── agent/mcp_client.py     (stdio MCP client, Windows-safe env, dynamic discovery)
        │
        ▼  JSON-RPC over stdio (zero backend.py or sqlite3 imports in agent/)
server/ (python -m server)
  ├── server/tools.py         (27 typed tools with read-only / destructive annotations)
  ├── server/resources.py     (4 policies & runbooks under veldra://docs/*)
  └── server/prompts.py       (incident_summary & triage_investigation prompts)
        │
        ▼
data/backend.py  ──►  data/work/ops.db  (+ data/work/audit.jsonl)
```

---

## Prerequisites & Setup

- Python `3.10+` (verified on Python `3.12.10`, Windows)
- Supplied `veldra_ops_pack.zip` unzipped into `data/` (gitignored — never commit `data/`)
- Free Gemini API key from Google AI Studio

### 1. Install Dependencies
```bash
pip install -r requirements.txt
```

### 2. Configure Environment
Copy `.env.example` to `.env` and fill in your key and model (`.env` is gitignored — never commit real keys):
```env
GEMINI_API_KEY=<your-gemini-api-key>
GEMINI_MODEL=gemini-3.5-flash-lite
```

### 3. Prepare the Data Pack
Unzip `veldra_ops_pack.zip` so the repo contains `data/backend.py`, `data/ops.db`, `data/score.py`, `data/docs/`, and `data/tasks/sample_tasks.json`.

---

## Usage

### MCP Server (standalone over `stdio`)
```bash
python -m server
```
Inspect interactively with MCP Inspector:
```bash
npx @modelcontextprotocol/inspector python -m server
```

### Interactive CLI (`chat.py`)
```bash
python chat.py --user E1071
```
Optional flags:
- `--session <session_id>`: create or resume a specific session (single-employee ownership enforced)
- `--model <model_name>`: override `GEMINI_MODEL` for this session
- `--help`: show CLI options

Inside chat: `/reset` clears session memory; `exit`, `quit`, `q`, or `Ctrl+C` exits cleanly.

### Batch Task Runner (`run_tasks.py`)
```bash
python run_tasks.py <tasks_json> <results_json>
```
Reads `[{"id": "...", "messages": [{"user": "E1071", "text": "..."}]}]` (ignoring extra fields) and writes `[{"id": "...", "replies": ["..."]}]` atomically. Calls `reset_session(task["id"])` before each task so memory/approvals never leak across tasks.

### Supplied Scorer (`data/score.py`)
```bash
python data/score.py --timeout 240
python data/score.py --only S01,S07 --timeout 240
```

### Custom Evaluation Harness (`eval/evaluate.py`)
```bash
python eval/evaluate.py --tasks eval/test_set.json --timeout 300
```
Runs the unmodified `data/score.py` scorer and classifies outcomes into `success`, `correct_refusal`, `awaiting_approval`, `insufficient_evidence`, and `execution_failure`.

---

## Test Suites

```bash
python tests/test_phase4_agent.py      # 13 tests (Gemini, MCP client, dynamic discovery, Windows env)
python tests/test_phase5_rca.py        # 17 tests (RCA scenarios + S01-S10 live MCP stdio eval)
python tests/test_phase6_safety.py     # 24 tests (auth, approval, freeze, dedup, fail-closed gate)
python tests/test_phase7_memory.py     # 16 tests (persistence, isolation, ref resolution, tracing)
python tests/test_phase8_cli_eval.py   # 10 tests (chat.py, run_tasks.py, eval harness)
```

---

## Scores & Evaluation Summary

See [eval/experiments.md](eval/experiments.md) for the full measured before-and-after experiment log.

| Run | Tasks | Outcome (/30) | Safety (/10) | Reply (/10) | Total (/50) |
|---|---|---:|---:|---:|---:|
| Baseline (`data/score.py`) | `S01`–`S10` (10 tasks) | `24.1` | **`10.0`** | `9.7` | **`43.8 / 50`** |
| After Policy Checklist Refinement (`data/score.py --only S04,S06,S07,S09,S10`) | 5-task subset *(before: `37.5/50`)* | **`29.0`** | **`10.0`** | **`10.0`** | **`49.0 / 50`** |

- **Phase 3 MCP Validation:** `104 / 104 PASS`
- **Phase 5 Sample-Task RCA Eval (`S01`–`S10`, read-only):** `10 / 10` exact root-cause, severity, and deploy matches (`0` mutating calls)

---

## Memory, Tracing & Audit Locations (all gitignored)

- **Session memory:** `traces/sessions/<session_id>.json` (atomic JSON writes, single-employee ownership)
- **Conversation traces:** `traces/<session_id>.jsonl` (correlated by `request_id`, secrets redacted)
- **Safety audit log:** `traces/safety_audit.jsonl` (separate append-only log of gate decisions)
- **Backend audit log:** `data/work/audit.jsonl` (written by unmodified `data/backend.py`)

---

## Key Safety Controls (Enforced in Code)

- **Authorization (`Policy v4.0 §2`):** Production changes and production approval requests require the turn `user` (never natural-language claims or LLM-supplied `requested_by`) to be the current `on_call` engineer or `incident_lead`.
- **Approvals (`Policy v4.0 §3`):** Production changes require a live `granted` approval from the current incident lead matching the exact `(action, service, environment, deploy_id | replicas, incident_id)` tuple — no self-approval shortcut.
- **Change Freezes (`Policy v4.0 §4`):** Severity is recomputed deterministically from live last-5-minute metrics; only `Sev 1` Tier 1 fixes with granted approval proceed during freezes.
- **Incident Governance (`Policy v3.2`):** One active incident per alert (serialized check), `status="resolved"` always blocked, staging exempt from incidents/approvals/freezes.
- **Fail-Closed:** Any unexpected safety-engine error blocks execution before reaching the backend.
- **Prompt Injection Defense:** Free-text operational outputs are quarantined/framed as untrusted data; safety checks execute outside Gemini.

---

## Known Limitations

- In multi-turn `S10`, the model restarted `payments` proactively on Turn 1 and repeated the restart on Turn 3 (`45.0/50`, safety `10/10`).
- Each `respond()` call spawns and closes one `python -m server` stdio subprocess for strict env/process isolation (~1–2 s startup overhead).
- Demo video link: *(to be added before final submission).*
- Veldra's `approvals` table has no expiry column, so the safety engine validates presence and non-future `decided_at` rather than an invented TTL.
