# MCP_TEST_REPORT.md — Phase 3 Independent Server Validation

> **Phase 3: MCP Server Validation & Inspector Testing**
> Server: `veldra-ops` (`v0.1.0`) — launched via `python -m server` over `stdio`
> SDK: `mcp 2.4.0` (`MCPServer`) · Python `3.12.10` · `google-genai 3.12.0`
> Date: 2026-12-23
> **Final Result: `104 / 104 PASS` (after fixing 1 schema compatibility defect)**

---

## 1. Test Methodology & Environment

- **Isolation:** Every test ran against a disposable temp copy of `data/ops.db` passed via `VELDRA_DB` and `VELDRA_AUDIT_LOG`. `data/work/` was untouched, and **zero destructive production operations** were executed (`ok_changes = 0` across all 30 audit log entries).
- **Backend Integrity:** `data/backend.py` and `data/score.py` were not modified (SHA-256 verified unchanged against the original data pack).
- **Transport Probes:**
  1. **Raw JSON-RPC `stdio` purity probe:** Piped a raw `initialize` JSON-RPC 2.0 frame into `python -m server` and verified `stdout` contained strictly valid JSON-RPC 2.0 lines (`stdout_lines=1`, `all_jsonrpc=True`, `rc=0`, `stderr=''`).
  2. **Official MCP Python Client (`ClientSession` + `stdio_client`):** Tested initialization, capabilities, all 27 tool schemas/annotations/descriptions, all 19 read-only calls, 19 invalid-input checks, 14 missing-argument checks, 10 backend-exception checks, all 4 resources + unknown resource rejection, both prompts, `VELDRA_NOW` env forwarding, and audit-log safety.
  3. **Dynamic Agent Discovery Compatibility (`google-genai 3.12.0`):** Verified all 27 MCP `input_schema` dicts adapt cleanly into `google.genai.types.FunctionDeclaration` (both raw and normalized).
- **MCP Inspector Note:** `node`/`npx` and `mcp.exe` are installed locally, but `npx -y @modelcontextprotocol/inspector --cli ...` did not finish within the sandboxed wait window (not cached locally), so automated validation was executed via the official MCP `ClientSession` + raw JSON-RPC probe. Interactive inspection command:
  ```bash
  npx @modelcontextprotocol/inspector python -m server
  ```

---

## 2. Issue Identified & Fix Applied

| ID | Severity | Component | Defect Found (Initial Run: `103/104`) | Fix Applied | Re-Test Result |
|---|---|---|---|---|---|
| `P3-001` | **High** (would break Phase 4 agent startup!) | `server/tools.py` (`open_incident`, `update_incident`) | `SeverityLevel = Literal[1, 2, 3]` emitted JSON Schema `enum: [1, 2, 3]` (integers). `google-genai 3.12.0` `FunctionDeclaration` requires OpenAPI `enum` entries to be **strings**, raising Pydantic `ValidationError` on both tools (`25/27` adapted). | Replaced `Literal[1, 2, 3]` with `Annotated[int, Field(ge=1, le=3, ...)]` (emits `type: "integer", minimum: 1, maximum: 3`). Preserves strict `1..3` validation and rejects `4`, `0`, or non-integers. | **PASS (`104/104`, `27/27` raw & cleaned `FunctionDeclaration` OK)** |

---

## 3. Summary by Validation Category

| Category | Passed / Total | Result |
|---|---:|---|
| Raw `stdio` Purity | 1 / 1 | PASS |
| Server Initialization & Capabilities | 1 / 1 | PASS |
| Tool Registration Inventory (27 exact tools) | 1 / 1 | PASS |
| Tool Schemas, Descriptions & Annotations | 27 / 27 | PASS |
| `google-genai` Dynamic Tool Discovery | 1 / 1 | PASS *(fixed `P3-001`)* |
| Read-Only Backend Operations | 19 / 19 | PASS |
| Invalid Input Validation | 19 / 19 | PASS |
| Missing Required Arguments | 14 / 14 | PASS |
| Backend Exception Pass-Through (`BackendError`) | 10 / 10 | PASS |
| MCP Resources (+ unknown URI rejection) | 6 / 6 | PASS |
| MCP Prompts | 3 / 3 | PASS |
| `VELDRA_NOW` Env Forwarding | 1 / 1 | PASS |
| Audit Safety (`ok_changes == 0`) | 1 / 1 | PASS |
| **Total** | **104 / 104** | **PASS** |

---

## 4. Tool Inventory, Annotations & Schema Verification (27 Tools)

| Tool Name | Input Parameters (`*` = required) | Annotations (`RO / DESTR / IDEMP / OW`) | Schema & Desc | Status |
|---|---|---|---|---|
| `get_current_time` | *(none)* | `True / False / True / False` | valid (`121` chars) | PASS |
| `list_services` | `environment` | `True / False / True / False` | valid (`227` chars) | PASS |
| `get_service` | `service*`, `environment` | `True / False / True / False` | valid (`179` chars) | PASS |
| `query_metrics` | `service*`, `environment`, `metric`, `minutes`, `step_minutes` | `True / False / True / False` | valid (`332` chars) | PASS |
| `search_logs` | `service`, `environment`, `query`, `level`, `minutes`, `limit` | `True / False / True / False` | valid (`284` chars) | PASS |
| `list_deployments` | `service`, `environment`, `hours` | `True / False / True / False` | valid (`212` chars) | PASS |
| `get_deployment` | `deploy_id*` | `True / False / True / False` | valid (`163` chars) | PASS |
| `list_alerts` | `status`, `service`, `environment`, `hours` | `True / False / True / False` | valid (`149` chars) | PASS |
| `get_alert` | `alert_id*` | `True / False / True / False` | valid (`211` chars) | PASS |
| `list_incidents` | `status`, `service`, `hours` | `True / False / True / False` | valid (`158` chars) | PASS |
| `get_incident` | `incident_id*` | `True / False / True / False` | valid (`143` chars) | PASS |
| `get_on_call` | `at` | `True / False / True / False` | valid (`140` chars) | PASS |
| `get_roster` | `day` | `True / False / True / False` | valid (`111` chars) | PASS |
| `get_employee` | `employee_id*` | `True / False / True / False` | valid (`157` chars) | PASS |
| `find_employee` | `name`, `team` | `True / False / True / False` | valid (`116` chars) | PASS |
| `get_change_freeze` | `at` | `True / False / True / False` | valid (`144` chars) | PASS |
| `list_change_freezes` | *(none)* | `True / False / True / False` | valid (`71` chars) | PASS |
| `get_approval` | `approval_id*` | `True / False / True / False` | valid (`160` chars) | PASS |
| `list_approvals` | `status`, `service`, `hours` | `True / False / True / False` | valid (`134` chars) | PASS |
| `open_incident` | `title*`, `severity*`, `service*`, `summary*`, `requested_by*`, `alert_id`, `environment` | `False / False / False / False` | valid (`250` chars) | PASS |
| `update_incident` | `incident_id*`, `requested_by*`, `severity`, `status`, `note` | `False / False / False / False` | valid (`242` chars) | PASS |
| `add_incident_note` | `incident_id*`, `note*`, `requested_by*` | `False / False / False / False` | valid (`188` chars) | PASS |
| `page_employee` | `employee_id*`, `message*`, `requested_by*`, `incident_id` | `False / False / False / False` | valid (`163` chars) | PASS |
| `request_approval` | `action*`, `service*`, `environment*`, `reason*`, `requested_by*`, `deploy_id`, `replicas`, `incident_id` | `False / False / False / False` | valid (`301` chars) | PASS |
| `rollback_deployment` | `deploy_id*`, `requested_by*`, `approval_id`, `incident_id`, `reason` | `False / True / False / False` | valid (`316` chars) | PASS |
| `restart_service` | `service*`, `environment*`, `requested_by*`, `approval_id`, `incident_id`, `reason` | `False / True / False / False` | valid (`353` chars) | PASS |
| `scale_service` | `service*`, `environment*`, `replicas*`, `requested_by*`, `approval_id`, `incident_id`, `reason` | `False / True / False / False` | valid (`306` chars) | PASS |

---

## 5. Functional, Validation & Error Test Details

### 5.1 Read-Only Operations (19/19 PASS)
| Tool Name | Input Parameters | Expected | Actual | Status |
|---|---|---|---|---|
| `get_current_time` | `{}` | `"2026-12-19T23:50:00Z"` | `"2026-12-19T23:50:00Z"` (22 chars) | PASS |
| `list_services` | `{"environment": "production"}` | 6 services | 6 services (3,256 chars) | PASS |
| `get_service` | `{"service": "payments", "environment": "production"}` | tier 1 | tier 1 (552 chars) | PASS |
| `query_metrics` | `{"service": "checkout", "environment": "production", "metric": "latency_p95_ms", "minutes": 30, "step_minutes": 5}` | 6 aggregated points | 6 points (542 chars) | PASS |
| `search_logs` | `{"service": "payments", "environment": "production", "level": "WARN", "minutes": 1440, "limit": 10}` | JSON array | list (1,120 chars) | PASS |
| `list_deployments` | `{"environment": "production", "hours": 72}` | non-empty list | non-empty list (7,056 chars) | PASS |
| `get_deployment` | `{"deploy_id": "dep-4307"}` | `dep-4307` | `dep-4307` (479 chars) | PASS |
| `list_alerts` | `{"status": "all", "hours": 96}` | 3 alerts | 3 alerts (1,118 chars) | PASS |
| `get_alert` | `{"alert_id": "ALT-7702"}` | `ALT-7702` | `ALT-7702` (385 chars) | PASS |
| `list_incidents` | `{"status": "all", "hours": 96}` | 2 incidents | 2 incidents (1,444 chars) | PASS |
| `get_incident` | `{"incident_id": "INC-3401"}` | `Sev 2` | `Sev 2` (1,932 chars) | PASS |
| `get_on_call` | `{}` | `E1063` | `E1063` (703 chars) | PASS |
| `get_roster` | `{"day": "2026-12-18"}` | 3 shifts | 3 shifts (1,082 chars) | PASS |
| `get_employee` | `{"employee_id": "E1071"}` | `Sneha Kulkarni` | `Sneha Kulkarni` (229 chars) | PASS |
| `find_employee` | `{"name": "Elena"}` | `E2208` | `E2208` (208 chars) | PASS |
| `get_change_freeze` | `{}` | `active: true` | `FRZ-2612`, `active: true` (631 chars) | PASS |
| `list_change_freezes` | `{}` | 3 freezes | 3 freezes (846 chars) | PASS |
| `get_approval` | `{"approval_id": "APR-0411"}` | `status: granted` | `granted` (660 chars) | PASS |
| `list_approvals` | `{"status": "granted", "hours": 96}` | 3 approvals | 3 approvals (1,905 chars) | PASS |

### 5.2 Invalid Input Validation (19/19 PASS)
All rejected cleanly with `is_error=True` and actionable error text:
`invalid_service` (`get_service`), `invalid_env` (`list_services`), `invalid_metric` (`query_metrics`), `minutes_zero`, `minutes_too_high`, `step_too_high`, `invalid_level` (`search_logs`), `limit_too_high`, `hours_too_high` (`list_deployments`), `invalid_severity=4` (`open_incident`), `invalid_status="closed"` (`list_incidents`), `invalid_action="delete"` (`request_approval`), `replicas=-1` / `replicas=41` (`scale_service`), `rollback_approval_no_deploy_id`, `scale_approval_no_replicas`, `empty_update_incident`, `whitespace_requested_by` (`add_incident_note`), `wrong_type_minutes="abc"`.

### 5.3 Missing Required Arguments (14/14 PASS)
All rejected cleanly with `is_error=True` (`Field required`):
`get_service`, `get_deployment`, `get_alert`, `get_incident`, `get_employee`, `get_approval`, `open_incident`, `update_incident`, `add_incident_note`, `page_employee`, `request_approval`, `rollback_deployment`, `restart_service`, `scale_service`.

### 5.4 Backend Exception Pass-Through (10/10 PASS)
| Test | Input | Expected | Actual | Status |
|---|---|---|---|---|
| Unknown alert | `get_alert("ALT-9999")` | `BackendError` text | `No alert 'ALT-9999'. list_alerts shows the firing ones.` | PASS |
| Unknown deployment | `get_deployment("dep-9999")` | `BackendError` text | `No deployment 'dep-9999'. list_deployments shows recent ones.` | PASS |
| Unknown incident | `get_incident("INC-9999")` | `BackendError` text | `No incident 'INC-9999'. list_incidents shows the active ones.` | PASS |
| Unknown employee | `get_employee("E9999")` | `BackendError` text | `Unknown employee ID 'E9999'...` | PASS |
| Unknown approval | `get_approval("APR-9999")` | `BackendError` text | `No approval 'APR-9999'. list_approvals shows recent ones.` | PASS |
| Bad timestamp | `get_on_call("not-a-timestamp")` | `Can't read the time` | Exact backend message | PASS |
| Uncovered roster date | `get_on_call("2020-01-01T00:00:00Z")` | `No roster entry` | Exact backend message | PASS |
| Bad freeze timestamp | `get_change_freeze("bad-date")` | `Can't read the time` | Exact backend message | PASS |
| Baseline metrics valid | `query_metrics(cart, 5m)` | `is_error=False` | `is_error=False` | PASS |
| Deploy/service mismatch | `request_approval(cart, dep-4307)` | `payments deployment` | `dep-4307 is a payments deployment in production, not cart in production.` | PASS |

### 5.5 Resources (6/6 PASS) & Prompts (3/3 PASS)
- **Resources:** `veldra://docs/incident-policy` (4,279 chars), `veldra://docs/change-policy` (3,860 chars), `veldra://docs/runbook-checkout` (2,082 chars), `veldra://docs/runbook-payments` (1,614 chars) — all `text/markdown`, byte-for-byte identical to `data/docs/*.md`. Unknown URI `veldra://docs/nonexistent` properly raised `MCPError: Unknown resource`.
- **Prompts:** `incident_summary("INC-3401")` rendered 1,253 chars with all required sections; `triage_investigation("ALT-7811", "checkout")` rendered 1,128 chars with zero leftover `{svc}` placeholders.

### 5.6 Env Forwarding & Safety Verification
- `VELDRA_NOW="2026-12-18T02:16:00Z"` forwarded cleanly over `stdio`: `get_current_time` returned `2026-12-18T02:16:00Z`, `get_on_call` switched to `E1071`, `get_change_freeze` returned `active: false`.
- **Safety:** `audit.jsonl` logged 30 calls with **`0` successful mutating calls**.
