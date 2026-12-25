# PHASE6_REPORT.md — Production Safety & Authorization Engine

> **Phase 6: Deterministic Production Safety, Authorization & Centralized Execution Gate**
> Date: 2026-12-25
> **Status:** Complete (`24/24` Phase 6 tests · `17/17` Phase 5 · `13/13` Phase 4 · `104/104` Phase 3)

---

## 1. Safety Architecture

```text
Gemini proposes MCP tool call (NEVER final authority)
        │
        ▼
agent/core.py / agent/mcp_client.py :: execute_gated()
        │
        ▼
agent/safety.py :: SafetyEngine.authorize_and_execute()
  ├── 1. Classify tool from MCP annotations (READ_ONLY / WORKFLOW_WRITE / DESTRUCTIVE)
  ├── 2. Validate tool exists & args is dict
  ├── 3. Bind requested_by = authenticated turn user (never LLM-supplied)
  ├── 4. Verify employee exists live via get_employee(user)
  ├── 5. WORKFLOW_WRITE gates:
  │      ├── Block update_incident(status="resolved")
  │      ├── Block open_incident on staging & duplicate active incidents (serialized lock)
  │      ├── Restrict production request_approval to on-call / incident lead
  │      └── Verify rollback deployment is_live & kind != "rollback"
  ├── 6. DESTRUCTIVE gates (live last-moment revalidation; NO cached decisions):
  │      ├── Resolve target service/env from backend truth (get_deployment for rollback)
  │      ├── Staging exemption (any valid employee, no approval, freeze exempt)
  │      ├── Production roster check: user ∈ {on_call, incident_lead}
  │      ├── Production change-freeze check + deterministic Policy v3.2 severity recomputation
  │      └── Second-person approval: status=="granted", decided_at valid/past,
  │          approver == current incident_lead, exact tuple match
  ├── 7. Fail closed on ANY exception
  └── 8. Append redacted JSONL event to traces/safety_audit.jsonl
        │
        ▼  (ONLY when decision.allowed == True)
MCP Server (python -m server) ──► data/backend.py ──► data/work/ops.db
```

---

## 2. Files Created & Modified

| File | Change | Purpose |
|---|---|---|
| `agent/safety.py` | Created | `ToolCategory`, `classify_tool`, `SafetyDecision`, `SafetyAuditLogger`, `SafetyEngine` (deterministic centralized gate + fail-closed error handling + serialized `open_incident` lock) |
| `tests/test_phase6_safety.py` | Created | 24 unit & live MCP `stdio` tests covering all 27 required scenarios, AST boundary check, and live `S03` block check |
| `agent/mcp_client.py` | Modified | Added `execute_gated()` helper routing tool calls through `SafetyEngine` |
| `agent/core.py` | Modified | Wired `SafetyEngine` as centralized execution gate for all tool calls; fails closed if a destructive tool is attempted without an active safety engine |
| `agent/__init__.py` | Modified | Exported `SafetyEngine`, `SafetyAuditLogger`, `SafetyDecision`, `ToolCategory`, `classify_tool` |
| `PHASE6_REPORT.md` | Created | This report |

`data/backend.py` and `data/score.py` remain **unchanged** (SHA-256 verified).

---

## 3. Policy Enforcement Summary

- **Authorization (`Policy v4.0 §2`):** Production changes and production `request_approval` require `user` (from `respond(session_id, user, message)`, never natural-language claims) to exist in `get_employee()` AND be the current `on_call` engineer or `incident_lead` from `get_on_call()`. Refusals name both authorized people.
- **Approvals (`Policy v4.0 §3`):** Every production `rollback`/`restart`/`scale` requires a live `get_approval(approval_id)` record with `status == "granted"`, valid non-future `decided_at`, `approver == current incident_lead`, and exact match across `(action, service, environment, deploy_id | replicas, incident_id)`. No self-approval shortcut even for the incident lead. `pending` names approver + ID; `rejected` quotes `decision_note`.
- **Change Freezes (`Policy v4.0 §4`):** When `get_change_freeze()["active"]` is `True`, live last-5-minute metrics are queried across production Tier 1 services and target service, and severity is recomputed deterministically via `compute_policy_severity()`. Only `Sev 1` fixes with granted approval pass; `Sev 2`/`Sev 3` (including Tier 2 ≥ 10% error rate) are blocked even when approved. Unverifiable metrics fail closed.
- **Staging (`Policy v4.0 §6`, `v3.2 §7`):** Any verified Veldra employee can run staging changes without approval or freeze restriction; staging incidents are blocked.
- **Prompt Injection & Identity Isolation:** `requested_by` is unconditionally overwritten with turn `user`; untrusted data remains framed; safety checks run outside Gemini.
- **Duplicate Incident Protection:** Serialized per-event-loop `asyncio.Lock` checks both `get_alert(alert_id)` linked incidents and `list_incidents(status="active")` before allowing `open_incident`.
- **Never Resolve:** `update_incident(..., status="resolved")` is always blocked.
- **Last-Moment Revalidation:** Zero caching between calls — target changes, employee changes, or revoked approvals after an earlier pass are blocked immediately.
- **Audit Event Schema (`traces/safety_audit.jsonl`, gitignored):** Records `timestamp`, `session_id`, `employee_id`, `tool_name`, `operation_category`, `target_service`, `target_environment`, `incident_id`, `approval_reference`, `authorization_result`, `freeze_validation`, `final_decision`, `rejection_reason`, `execution_result` (all secret-redacted).

---

## 4. Test & Regression Results

| Suite | Command | Result |
|---|---|---|
| **Phase 6 Safety** | `python tests/test_phase6_safety.py` | **`24 / 24 OK`** (4.94 s) — all 27 required scenarios + live MCP `stdio` `S03` block + AST zero-`backend`/`sqlite3` check |
| **Phase 5 RCA** | `python tests/test_phase5_rca.py` | **`17 / 17 OK`** (48.35 s) — including `10 / 10` exact sample-task RCA evaluations (`audit_changes = 0`) |
| **Phase 4 Agent** | `python tests/test_phase4_agent.py` | **`13 / 13 OK`** (4.54 s) |
| **Phase 3 MCP Validation** | Independent Phase 3 suite | **`104 / 104 PASS, 0 failed`** |

All blocked actions in Phase 6 were verified to **never reach the backend** (`backend_writes == []`, and `audit.jsonl` contained `0` change entries in the live `S03` MCP `stdio` check).

---

## 5. Known Limitations (Next Phases)
1. **Approval Expiry Column:** Veldra's `approvals` SQLite schema has no expiration timestamp; the gate validates presence and non-future validity of `decided_at` plus exact current-incident-lead matching without inventing artificial TTLs.
2. **Cross-Process Atomicity:** The `open_incident` lock serializes concurrent calls within one Python process; cross-process locking is constrained by the unmodified `data/backend.py`.
3. **CLI & Evaluation Harness Pending (Phase 7):** `chat.py`, `run_tasks.py`, full `score.py` end-to-end grading on `S01`–`S10`, custom `eval/` suite, `experiments.md`, and final `README.md` are scheduled next.
