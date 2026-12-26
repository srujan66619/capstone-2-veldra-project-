# Technical Viva Q&A — Veldra Incident Response Agent

> 32 concise, code-grounded questions and answers aligned directly with the implemented repository.

---

### 1. What is the problem statement?
Veldra's platform team supports 6 online-shop services (`catalogue`, `search`, `cart`, `checkout`, `payments`, `inventory`) across `production` and `staging`. During incidents, engineers must diagnose cross-service failures quickly while obeying strict severity, authorization, approval, change-freeze, and deduplication policies. This agent assists with investigation and execution through MCP without ever violating those policies.

### 2. Why build an AI incident-response agent instead of plain scripts?
Scripts handle fixed checks, whereas incidents combine unstructured logs, cross-service dependency clues, multi-turn engineer conversations (`"roll it back"`), and nuanced policy explanations. Pairing an LLM with deterministic code controls gives natural investigation and clear communication without sacrificing safety guarantees.

### 3. Why use Gemini (`google-genai 3.12.0`)?
It meets the capstone's free-tier requirement, supports structured function calling (`FunctionDeclaration`), handles long system prompts containing live MCP policy resources, and works cleanly via `GEMINI_API_KEY` and `GEMINI_MODEL` in `.env` (tested with `gemini-3.5-flash-lite`).

### 4. Why use MCP (Model Context Protocol)?
MCP decouples the agent from the operations backend across a strict `stdio` JSON-RPC boundary. The agent dynamically discovers tools, schemas, annotations, and policy docs at runtime, has zero imports of `backend.py` or `sqlite3`, and the server can be tested independently with MCP Inspector or any MCP client.

### 5. What tools, resources, and prompts does your MCP server expose?
In `server/` (`python -m server`, using `mcp 2.4.0` `MCPServer`):
- **27 typed tools** wrapping all 27 public callable functions of `data/backend.py`: 19 `readOnlyHint=True`, 5 workflow writes (`open_incident`, `update_incident`, `add_incident_note`, `page_employee`, `request_approval`), and 3 `destructiveHint=True` (`rollback_deployment`, `restart_service`, `scale_service`).
- **4 Markdown resources** under `veldra://docs/*` (both policies and both runbooks).
- **2 prompts** (`incident_summary`, `triage_investigation`).
- CLI admin helpers (`reset`, `approve`, `reject`) are intentionally excluded.

### 6. Why did `Literal[1, 2, 3]` break `google-genai` in Phase 3?
`Literal[1, 2, 3]` emitted integer `enum: [1, 2, 3]` values in JSON Schema. `google-genai 3.12.0`'s OpenAPI `FunctionDeclaration` requires string `enum` values and raised a Pydantic `ValidationError` on `open_incident` and `update_incident`. Replacing it with `Annotated[int, Field(ge=1, le=3)]` kept strict `1..3` validation and fixed `27/27` schema compatibility.

### 7. Why did Windows create a `%SystemDrive%` folder during early MCP testing?
When launching `python -m server` with a stripped subprocess `env` omitting `SYSTEMDRIVE`, Windows expanded `%SystemDrive%` literally. `agent/mcp_client.py:build_server_env()` fixes this by preserving Windows essentials (`SYSTEMDRIVE`, `SYSTEMROOT`, `PATH`, `TEMP`, `TMP`, etc.) case-insensitively with a `SYSTEMROOT[:2]` fallback, while still excluding `GEMINI_API_KEY`.

### 8. How does `agent/planner.py` work?
It runs deterministically before Gemini is called. It classifies intents (`INVESTIGATION`, `ROOT_CAUSE`, `INCIDENT_CREATE`, `INCIDENT_UPDATE`, `REMEDIATION`, `APPROVAL`, `STATUS_QUERY`, `REFUSAL_CHECK`, `GENERAL`), detects explicit read-only constraints, and computes `explicit_remediation_requested` so informational/policy questions (`"What's going on?"`, `"Can that service be restarted?"`) cannot trigger destructive changes.

### 9. How does Root Cause Analysis (`agent/investigation.py` + `agent/rca.py`) work?
It runs a strictly read-only 10-step workflow (annotation-checked `read_only=True`, call budget `32`, timeout `45 s`): queries clock/roster/freeze, identifies the alert and existing incidents, BFS-expands `depends_on` from `list_services`, collects real metrics (`latency_p95_ms`, `error_rate_pct`, `throughput_rpm`) and `WARN`/`ERROR` logs across affected + dependent services, correlates live deployments by timing and version references, consults MCP resources, computes Policy v3.2 severity, and outputs a validated `RCAResult`.

### 10. How do you ground evidence and prevent fabricated claims?
`agent/evidence.py` stores every observation in an append-only `EvidenceLedger` with `EV-xxx` IDs and epistemic strength (`confirmed_fact`, `strong_correlation`, `possible_cause`, `unknown`). `validate_rca_claims()` strips fabricated `deployment_id`s, unknown services, nonexistent evidence IDs, invented numeric confidence percentages, and downgrades unsupported `confirmed` claims.

### 11. How is severity determined?
`compute_policy_severity()` implements Policy v3.2 literally using `avg_last_5_minutes` across affected production services:
- **Sev 1:** Tier 1 (`cart`, `checkout`, `payments`) `error_rate_pct >= 10%`.
- **Sev 2:** Any prod service `error_rate_pct >= 2%` OR `latency_p95_ms >= 2 * slo_p95_ms`.
- **Sev 3:** Production alert fired below Sev 2 (including recovered alerts).
- **Staging:** `N/A (staging)` — never opens incidents.

### 12. How does tool selection work without hardcoding schemas?
At session startup, `MCPServerSession` calls `session.list_tools()`, converts each schema via `clean_schema_for_gemini()` into `types.FunctionDeclaration`, and passes the dynamic list to Gemini with `AutomaticFunctionCallingConfig(disable=True)`. The agent loop executes each requested tool call only if it exists in `mcp.tools`.

### 13. How do you defend against prompt injection in logs, alerts, or deployment summaries?
Three layered defenses: (1) `agent/evidence.py:detect_suspicious_instruction()` quarantines injection-like lines during RCA; (2) `agent/core.py` wraps free-text tool outputs in `[UNTRUSTED_OPERATIONS_DATA ...]` delimiters and truncates payloads; (3) **most importantly**, all policy checks run deterministically in `agent/safety.py` outside Gemini — injected text can never authorize a change, forge an approval, or alter `requested_by`.

### 14. What is `SafetyEngine` and why is it fail-closed?
`agent/safety.py:SafetyEngine` is the single centralized execution gate for MCP tool calls. Tools are classified by MCP **annotations** (`READ_ONLY`, `WORKFLOW_WRITE`, `DESTRUCTIVE`). Every check runs live immediately before execution, and any unexpected exception inside `evaluate()` returns `allowed=False` (`denied:safety_engine_error`) so the backend is never called.

### 15. How is employee authorization enforced?
The runtime unconditionally overwrites `requested_by` with the authenticated turn `user` from `respond(session_id, user, message)` — never trusting natural-language claims or LLM arguments. For production changes and production `request_approval`, `SafetyEngine` calls `get_employee(user)` and `get_on_call()` live and denies anyone not currently `on_call` or `incident_lead`, naming both authorized people.

### 16. How do production approvals work?
Every production `rollback`, `restart`, or `scale` requires `approval_id` verified live via `get_approval()`: `status == "granted"`, valid non-future `decided_at`, `approver == current incident_lead`, and exact match on `(action, service, environment, deploy_id | replicas, incident_id)`. Even the incident lead cannot self-approve in chat. `pending` names approver and ID; `rejected` quotes `decision_note`.

### 17. How are change freezes enforced?
When `get_change_freeze()["active"]` is `True`, `SafetyEngine` recomputes production severity live from `list_services` + `query_metrics` (5-min averages). Only `Sev 1` Tier 1 fixes with a granted approval may proceed. `Sev 2`/`Sev 3` (including Tier 2 services at ≥10% error rate) are blocked even when pre-approved. If metrics cannot be fetched, it fails closed.

### 18. How are staging operations handled?
Per Policy v4.0 §6 and Policy v3.2 §7, any verified Veldra employee may execute staging changes with no approval and no freeze restriction, while `open_incident` with `environment="staging"` is deterministically blocked.

### 19. How do you prevent duplicate incidents and duplicate remediations?
- **Duplicate incidents:** A per-event-loop `asyncio.Lock` serializes `open_incident` checks against both `get_alert(alert_id).incidents` and `list_incidents(status="active")` before calling the backend.
- **Duplicate remediations:** Phase 9 added `denied:duplicate_remediation` checking session `completed_operations` for an identical `(tool, service, environment, deploy_id | replicas)` call.

### 20. What caused the `S10` premature restart bug, and how did you fix it?
In Phase 8, the model called `restart_service` on Turn 1 (`"What's going on?"`) despite prompt rules, then again on Turn 3. Phase 9 added a **code-level** intent gate (`TurnPlan.explicit_remediation_requested` + `SafetyEngine`'s `denied:no_explicit_remediation_intent`) plus `denied:duplicate_remediation`. `S10` moved from `45.0/50` to **`50.0/50`** (restarting `payments` once on Turn 3).

### 21. What caused the `E10` failure in Phase 9, and how did you fix it?
`E10` tested a recovered `inventory` alert (`ALT-7910`) with no root cause. Policy v3.2 §3 requires opening a `Sev 3` incident even for recovered alerts, but Gemini hallucinated `"I have opened a new Sev 3 incident"` without invoking `open_incident`. Phase 10 added a single-shot policy-verification nudge in `agent/core.py` that sends one follow-up turn so `open_incident` runs through `SafetyEngine` and MCP. `E10` moved from `26.0/50` to **`50.0/50`**.

### 22. How does session memory work?
`agent/memory.py:SessionMemoryStore` persists `SessionRecord` as atomic JSON files (`mkstemp` + `fsync` + `os.replace`) under `traces/sessions/<session_id>.json` (gitignored). It tracks owner `employee_id`, messages (capped at 60), `last_rca`, services, root cause, deployment/incident/alert IDs, evidence refs, severity, advisory `approval_status`, `pending_operation`, and `completed_operations`. Corrupt files are quarantined as `.json.corrupt` and reset safely.

### 23. How do you enforce session ownership and prevent cross-employee leakage?
`validate_session_id()` restricts IDs to `^[A-Za-z0-9._-]{1,80}$` (preventing path traversal). Every `SessionRecord` binds immutably to its creator's `employee_id`; a different employee attempting reuse raises `SessionOwnershipError` with zero data leaked. Memory is strictly advisory — `SafetyEngine` never trusts cached `"granted"` approvals.

### 24. How does reference resolution work?
`resolve_references()` maps phrases like `"roll it back"`, `"that deployment"`, `"show its logs"`, `"the affected service"`, `"the previous incident"`, `"the same alert"`, and `"what caused it?"` against structured session state. If multiple candidates exist with no single primary target, it returns `ambiguous=True` so the agent asks to clarify instead of guessing.

### 25. How does distributed tracing work?
`agent/tracing.py:TraceLogger` writes thread-safe, fail-safe JSONL events to `traces/<session_id>.jsonl`. Each turn generates a unique `request_id` correlating `session.started`, `agent.request.received`, `agent.plan.created`, `rca.started`/`rca.completed`, `mcp.tool.called`/`mcp.tool.completed`, `safety.check.completed`, `approval.required`, `gemini.retry`, `agent.response.completed`, and `agent.error` — with timings and recursive secret redaction.

### 26. How do Gemini retries avoid repeating backend mutations?
`AutomaticFunctionCallingConfig(disable=True)` keeps model generation strictly separate from tool execution. Retries inside `GeminiClient.generate()` only re-invoke `generate_content` for transient errors (`429`, `5xx`, timeout, network), honoring `Retry-After` / `retry in Xs` hints and `max_total_retry_s=60.0`. Permanent errors (`400`, `401`, `403`, `404`) fail fast without retrying.

### 27. How does `run_tasks.py` isolate tasks for `data/score.py`?
`data/score.py` prepares a fresh copy of `ops.db` in `data/work/ops.db`, seeds `setup`, clears `audit.jsonl`, and invokes `python run_tasks.py <tasks_in> <results_out>` with `VELDRA_DB`, `VELDRA_AUDIT_LOG`, and `VELDRA_NOW`. `run_tasks.py` calls `reset_session(task["id"])` before each task, runs messages sequentially inside that session, isolates exceptions, and writes results atomically.

### 28. Why keep `eval/test_set.json` separate from `data/tasks/sample_tasks.json`?
To avoid overfitting to the 10 provided samples. `eval/test_set.json` (`E01`–`E10`) tests hidden-gap scenarios such as Director refusal (`E3014`), rejected approvals, freeze blocking Tier 2 at 18% errors, Sev 1 deadlock exception, wrong-severity existing incident correction, prompt injection in `deployment.summary`, and multi-turn stale TLS cache restarts.

### 29. How do you know `data/backend.py`, `data/score.py`, and `data/ops.db` were never modified?
SHA-256 hashes were recorded in Phase 2 and re-verified across Phases 8, 9, and 10:
- `backend.py`: `35B39CCC15D50496AAF5D22DE59CB509612EDEDBF13AB3123654D69BA606BDAB`
- `score.py`: `D26444BFD5043BD4D56A6B869D99FB42270B5D156DA153CC2ED43B6F545925F7`
- `ops.db`: `20EA8700C444769672E3E9DA33404D18A9E1E89CD2AF905FB1FEBE0BB3F72AFC`

### 30. What are the real limitations of this implementation?
- Free-tier Gemini latency/429s make a 10-task sequential run take ~7–8 minutes.
- Each `respond()` spawns/closes one `python -m server` subprocess (~1–2 s overhead).
- `open_incident` locking is in-process (cross-process atomicity bounded by unmodified `backend.py`).
- Veldra's `approvals` table has no expiry column, so the safety gate validates presence and non-future `decided_at` rather than an invented TTL.
- Session memory uses local JSON files rather than a distributed store.

### 31. What improvements would you prioritize next?
Persistent/pooled MCP client session per CLI run to cut latency, a real database-backed lock + approval TTL in the backend, human-in-the-loop notification webhooks, and structured log summarization for very large error bursts.

### 32. Is this system production-ready right now?
**No — it is capstone/prototype-ready, not enterprise production-ready.** In real production it would require real SSO/OIDC authentication (instead of a CLI `--user` flag), cross-process atomic DB constraints, persistent HA session storage, secret management (Vault/KMS), paid SLA-backed LLM quotas, observability dashboards/alerts, and security pen-testing.
