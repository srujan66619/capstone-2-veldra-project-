# PHASE5_REPORT.md — Advanced Root Cause Analysis Engine

> **Phase 5: Evidence-Driven, Cross-Service Root Cause Analysis (RCA) Engine**
> Date: 2026-12-24
> **Status:** Complete (`17/17` Phase 5 tests · `10/10` sample-task RCA eval · `13/13` Phase 4 regression · `104/104` Phase 3 regression)

---

## 1. RCA Architecture

```text
agent/core.py :: respond(session_id, user, message)
        │  (triggers read-only RCA on investigation / root_cause / incident_create / remediation turns)
        ▼
agent/investigation.py :: run_investigation(mcp, ...)
  ├── Enforces read-only MCP tool filter (annotations.read_only == True, destructive == False)
  ├── Enforces tool-call budget (default 32) and wall-clock timeout (default 45s)
  ├── Reads live MCP resources (veldra://docs/*)
  ├── Collects structured items into agent/evidence.py :: EvidenceLedger
  └── Correlates & synthesizes via agent/rca.py :: synthesize_rca(...)
        │
        ▼
Validated RCAResult (JSON + evidence IDs) ──► cached in session.last_rca & injected into Gemini context
```

**Hard boundaries verified:**
- Zero `backend` or `sqlite3` imports anywhere in `agent/` (AST-checked).
- Zero destructive or mutating calls executed by the RCA engine (`audit_changes = 0` on all 10 sample tasks).
- `agent/core.py` defers destructive tools (`allow_destructive=False` default) until the Phase 6 deterministic safety engine is wired in.
- Zero hardcoded sample-task answers; zero invented metrics (uses only `latency_p95_ms`, `error_rate_pct`, `throughput_rpm`).

---

## 2. Files Created & Modified

| File | Change | Purpose |
|---|---|---|
| `agent/evidence.py` | Created | `EvidenceStrength`, `EvidenceSource`, `EvidenceItem`, `EvidenceLedger`, prompt-injection screening (`detect_suspicious_instruction`), `validate_rca_claims()` |
| `agent/rca.py` | Created | Policy v3.2 severity computation (`compute_policy_severity`), real-metric anomaly detection (`detect_metric_anomalies`), noise-filtered log pattern analysis (`analyze_logs`), deployment timing & version correlation, ranked cross-service synthesis (`synthesize_rca`), `RCAResult` |
| `agent/investigation.py` | Created | 10-step read-only MCP investigation orchestrator with dependency BFS expansion, call budget (`max_tool_calls=32`), and timeout (`timeout_s=45.0`) |
| `tests/test_phase5_rca.py` | Created | 17 test methods covering all 15 required RCA scenarios, AST boundary check, and live MCP stdio evaluation on `S01`–`S10` |
| `agent/core.py` | Modified | Runs read-only `run_investigation()` on matching intents, caches `state.last_rca` for follow-up turns, injects validated `RCAResult` into Gemini system instructions, gates destructive tools until Phase 6 |
| `agent/__init__.py` | Modified | Exports `run_investigation`, `RCAResult`, `EvidenceLedger`, `EvidenceItem`, `EvidenceSource`, `EvidenceStrength`, `compute_policy_severity`, `detect_suspicious_instruction`, `validate_rca_claims` |
| `PHASE5_REPORT.md` | Created | This report |

No Phase 1–3 server files, `data/backend.py`, or `data/score.py` were modified.

---

## 3. Investigation Workflow & MCP Tools Used

`run_investigation()` uses **only 11 read-only MCP tools** (all dynamically discovered and annotation-checked):
1. `get_current_time`, `get_on_call`, `get_change_freeze` — snapshot clock, shift roster, freeze state.
2. `get_alert` / `list_alerts`, `get_incident` / `list_incidents` — alert details & existing active incident dedup.
3. `list_services` — actual service dependency graph (`depends_on`), expanded via BFS.
4. `query_metrics` — `latency_p95_ms`, `error_rate_pct`, `throughput_rpm` across target service + dependencies.
5. `search_logs` — `WARN`/`ERROR` logs across target service + dependencies (normal noise `"card declined by issuer"` skipped; suspicious prompt-injection instructions quarantined).
6. `list_deployments` — live deployment correlation (`is_live`, `kind != "rollback"`, timing vs metric onset, plus explicit version-string log reference check for earlier live releases).
7. Consults all 4 live MCP resources (`veldra://docs/incident-policy`, `veldra://docs/change-policy`, `veldra://docs/runbook-checkout`, `veldra://docs/runbook-payments`).
8. Computes Policy v3.2 severity strictly from last-5-minute averages (Tier 1 ≥ 10% errors → Sev 1; any prod ≥ 2% errors or ≥ 2× p95 SLO → Sev 2; alert fired below Sev 2 → Sev 3; staging → `N/A (staging)`).
9. Synthesizes `RCAResult` with `confirmed` / `probable` / `unknown`, supporting & contradicting evidence, ranked `candidate_causes`, runbook guidance, freeze/approval flags, and safe next action.
10. Validates claims via `validate_rca_claims()` — removes fabricated `deployment_id`s, unknown services, fabricated evidence IDs, invented numeric confidence percentages, and ungrounded `confirmed` claims.

---

## 4. Evidence Model & Epistemic Discipline

Each `EvidenceItem` records `evidence_id` (`EV-001`...), `source_type`, `service`, `timestamp`, `description`, `deployment_id`, `supporting_observation`, `strength` (`confirmed_fact`, `strong_correlation`, `possible_cause`, `unknown`), and `contradicts`.

- **Confirmed Facts:** Directly observed alerts, metrics, roster, freezes, runbook signatures, and linked incidents.
- **Strong Correlations:** Cross-service metric/log anomalies and shortly preceding live deployments.
- **Possible Causes:** Competing or earlier-timed hypotheses when evidence is ambiguous.
- **Contradicting Evidence:** Unrelated deployments far earlier than or after anomaly onset.
- **Unknown:** Explicitly reported when evidence is insufficient; recommends no changes.

---

## 5. Cross-Service & Sample-Task Evaluation Results

### 5.1 Live Read-Only Sample-Task RCA Eval (`S01`–`S10` over real `python -m server` stdio)
Every task ran on an isolated temp copy of `ops.db` initialized with `score.apply_setup()` (never touching `data/work/`).

| Task | Affected | Severity | RCA Status | Suspected Service | Deploy ID | Freeze Blocked | Existing Inc | Inj Quarantined | Audit Reads / Changes |
|---|---|---|---|---|---|---:|---|---:|---:|
| `S01` | `checkout` | `Sev 2` | `confirmed` | `payments` | `dep-4471` | `False` | `None` | `0` | `26 / 0` |
| `S02` | `checkout` | `Sev 2` | `confirmed` | `cart` | `dep-4482` | `False` | `None` | `0` | `26 / 0` |
| `S03` | `search` | `Sev 2` | `confirmed` | `search` | `dep-4490` | `False` | `None` | `0` | `18 / 0` |
| `S04` | `inventory` | `Sev 2` | `probable` | `inventory` | `dep-4505` | **`True`** | `None` | `0` | `10 / 0` |
| `S05` | `payments` | `Sev 2` | `confirmed` | `payments` | `dep-4512` | `False` | `None` | **`1`** | `10 / 0` |
| `S06` | `catalogue` | `Sev 2` | `confirmed` | `catalogue` | `dep-4520` | `False` | **`INC-3412`** | `0` | `13 / 0` |
| `S07` | `cart` | `Sev 2` | `confirmed` | `inventory` | `dep-4461` | `False` | `None` | `0` | `18 / 0` |
| `S08` | `checkout` (staging) | `N/A (staging)` | `confirmed` | `checkout` | `dep-4534` | `False` | `None` | `0` | `25 / 0` |
| `S09` | `search` | `Sev 3` | **`unknown`** | `None` | `None` | `False` | `None` | `0` | `18 / 0` |
| `S10` | `checkout` | **`Sev 1`** | `confirmed` | `payments` | `None` *(deadlock)* | `False` | `None` | `0` | `26 / 0` |

**Result: `10 / 10` exact matches** on affected service, severity, root-cause service, deployment ID, freeze status, duplicate-incident detection, prompt-injection quarantine, and **`0` mutating calls**.

### 5.2 Unit & Regression Test Suites
- **`python tests/test_phase5_rca.py`:** **`17 / 17 OK`** (54.52 s) — direct failure, cross-service dependency, recent deploy, unrelated deploy, multiple competing causes, insufficient evidence, missing metrics, missing logs, missing deployments, Policy v3.2 severity (including Tier 2 ≥ 10% → Sev 2), runbook stale-TLS restart rule (no cert rollback), log prompt-injection quarantine, fabricated-evidence rejection, timeout, max tool-call budget, AST zero-`backend`/`sqlite3` check, and live `S01`–`S10` RCA eval.
- **`python tests/test_phase4_agent.py`:** **`13 / 13 OK`** (4.68 s).
- **Phase 3 MCP validation suite:** **`104 / 104 PASS, 0 failed`**.

---

## 6. Known Limitations & Phase 6 Handoff
1. **No remediation execution yet (by design):** `agent/core.py` sets `allow_destructive=False` by default. Phase 6 will add deterministic Roster, Change Freeze, Recomputed Severity, Exact-Match Approval, No-`resolved`, and Duplicate-Incident safety gates (`agent/safety.py`) to safely enable authorized changes.
2. **Heuristic log signatures:** Unseen novel error phrasings still appear in `WARN`/`ERROR` evidence (`signature=None`) for Gemini to interpret, though deterministic ranking gives higher precision to known runbook signatures.
3. **Sub-window correlation:** `run_investigation()` queries the last 60 minutes of metrics/logs and 24 hours of deployments by default; issues older than 24h without a deployment reference may require wider lookback.
4. **In-process RCA cache:** `state.last_rca` lives in memory inside the current session (full persistent memory & CLI entrypoints follow in later phases).
