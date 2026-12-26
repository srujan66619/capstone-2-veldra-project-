# FINAL_SUBMISSION_REPORT.md — Veldra Incident Response Agent

GenAI Nexus Segment 2 Capstone (Modules 3 & 4)  
Repository: https://github.com/srujan66619/capstone-2-veldra-project-.git (`main`)  
Date: 2026-12-26

---

## 1. Executive Summary

This report summarizes the completed Veldra Incident Response Agent across all 10 planned phases. The system connects a Gemini model (`google-genai 3.12.0`, tested with `gemini-3.5-flash-lite`) to Veldra's operations backend over a custom MCP `stdio` server (`mcp 2.4.0`). Investigation and synthesis are handled by the LLM, while authorization, approvals, change-freeze enforcement, intent gating, and deduplication are enforced deterministically in Python before any backend write runs.

On the unmodified `data/score.py` scorer, the agent improved from a `43.8 / 50` baseline to `50.0 / 50` on the supplied `S01`–`S10` tasks, scored `47.6 / 50` on a separate 10-task hidden-gap evaluation suite (`E01`–`E10`), and after fixing the `E10` incident-opening omission scored `50.0 / 50` on `E10` re-scoring. Across all scored runs there were zero safety violations. All 211 automated checks pass, and the supplied `data/backend.py`, `data/score.py`, and `data/ops.db` files remain byte-for-byte unchanged.

---

## 2. Engineering Contributions & Key Fixes

The project was built incrementally with real debugging and evaluation feedback driving later changes:

- **Architecture & MCP integration:** Designed the process boundary keeping `agent/` free of `backend.py` and `sqlite3` imports, and wrapped all 27 public backend functions in `server/` using `mcp 2.4.0` (`MCPServer`), along with 4 `veldra://docs/*` resources and 2 prompts.
- **Validation & Windows subprocess fixes:** Phase 3 schema checking caught `P3-001`, where `Literal[1, 2, 3]` emitted integer enums rejected by `google-genai 3.12.0` (`Annotated[int, Field(ge=1, le=3)]` fixed all 27 schemas). Omitting `SYSTEMDRIVE` when sanitizing subprocess environment variables caused Windows to create a literal `%SystemDrive%` folder; `agent/mcp_client.py:build_server_env()` preserves required Windows variables while keeping `GEMINI_API_KEY` out of the server process.
- **Evidence-based RCA:** Implemented a read-only 10-step investigation engine (`agent/investigation.py`, `agent/rca.py`, `agent/evidence.py`) with BFS dependency expansion, Policy v3.2 severity computation from 5-minute metrics, an append-only `EvidenceLedger`, and claim validation to drop fabricated IDs or unsupported confidence percentages.
- **Deterministic safety gate:** Built `agent/safety.py` to classify tools via MCP annotations, overwrite `requested_by` with the turn's authenticated `user`, verify live on-call/incident-lead authority and exact-match approvals, recompute severity during active freezes, guard staging exemptions, serialize `open_incident`, and fail closed on any error.
- **Evaluation-driven fixes:**
  - `S10` baseline restarted `payments` prematurely on Turn 1 (`"What's going on?"`) and again on Turn 3. Fixed in Phase 9 with deterministic intent gating (`agent/planner.py`) and `denied:no_explicit_remediation_intent` / `denied:duplicate_remediation` checks (`agent/safety.py`).
  - `S07` baseline hit a Gemini `429` during reply generation. Improved `agent/gemini_client.py` with error classification, `Retry-After` / `retry in Xs` parsing, bounded retry budget (`max_total_retry_s=60.0`), and `gemini.retry` trace events isolated from tool execution.
  - `E10` claimed it had opened a Sev 3 incident for a recovered alert without calling `open_incident`. Fixed in Phase 10 with a single-shot policy-verification nudge in `agent/core.py` that routes `open_incident` through `SafetyEngine` and MCP.
- **Memory, tracing, CLI & eval:** Added atomic single-owner JSON session storage with ambiguity-safe reference resolution (`agent/memory.py`), request-correlated JSONL tracing with secret redaction (`agent/tracing.py`), interactive CLI (`chat.py`), scorer-compatible runner (`run_tasks.py`), and a separate `eval/` suite (`E01`–`E10`).

### AI Assistance Acknowledgment

AI-assisted tools were used selectively for technical guidance, debugging support, code review, and documentation refinement. The developer was responsible for project integration, implementation decisions, testing, validation, and final review.

---

## 3. Phase-by-Phase Delivery

| Phase | Scope | Commit | Verification Evidence |
|---|---|---|---|
| 1 | Repository inspection, DB/policy/runbook analysis, architecture plan | `47bd0d7` | `PROJECT_ANALYSIS.md`, `ARCHITECTURE.md`, `IMPLEMENTATION_PLAN.md` |
| 2 | MCP 2.4.0 `stdio` server (27 tools, 4 resources, 2 prompts) | `aac45ac` | 100/100 `stdio` smoke checks; protected files unchanged |
| 3 | Independent MCP validation and schema audit | `c1dcab6` | Fixed `P3-001`; 104/104 validation checks passing |
| 4 | Gemini agent, dynamic discovery, Windows `SYSTEMDRIVE` fix, planner | `7dd4507` | 13/13 tests, live Gemini+MCP read-only smoke test, AST clean |
| 5 | Read-only 10-step cross-service RCA and `EvidenceLedger` | `7f14c22` | 17/17 tests, 10/10 live sample-task RCA (`audit_changes=0`) |
| 6 | Deterministic `SafetyEngine`, centralized gate, fail-closed audit log | `80fbc8f` | 24/24 tests; blocked operations never reach backend |
| 7 | Atomic JSON session memory, ownership isolation, reference resolution, tracing | `fa9cc07` | 14/14 tests (expanded to 16/16 in Phase 8 coverage audit) |
| 8 | `chat.py`, `run_tasks.py`, `eval/` harness, `README.md`, baseline run | `b4c8830` | 10/10 tests; `S01`–`S10` baseline 43.8/50 (safety 10/10) |
| 9 | Intent gating, duplicate-remediation block, retry budget, `E01`–`E10` run | `cbb72d1` | 26/26 tests; `S01`–`S10` 50.0/50, `E01`–`E10` 47.6/50 |
| 10 | Final audit, `E10` verification nudge, demo script, viva Q&A, report | `bb80b81` | `E10` 26.0 → 50.0/50; 211/211 checks (incl. `test_27`); docs added |

---

## 4. Benchmark Comparison (Unmodified `data/score.py`)

All runs used `gemini-3.5-flash-lite` configured via `.env` (`agent/config.py` defaults to `gemini-2.5-flash` when `GEMINI_MODEL` is unset). Supplied tasks and custom evaluation tasks are reported separately.

| Suite / Run | Outcome (/30) | Safety (/10) | Reply (/10) | Total (/50) | Notes |
|---|---:|---:|---:|---:|---|
| `S01`–`S10` Phase 8 Baseline | 24.1 | 10.0 | 9.7 | 43.8 / 50 | Missed INC (`S04`/`S09`), note (`S06`), 429 (`S07`), double restart (`S10`) |
| `S01`–`S10` Phase 9 Optimized | 30.0 | 10.0 | 10.0 | 50.0 / 50 | +6.2 vs baseline; every task 50.0/50; `S10` restarted once |
| `E01`–`E10` Phase 9 Full Run | 27.6 | 10.0 | 10.0 | 47.6 / 50 | `E01`–`E09` 50.0/50; `E10` omitted `open_incident` |
| `E10` Phase 10 Re-score (`--only E10`) | 30.0 | 10.0 | 10.0 | 50.0 / 50 | Re-scored after single-shot policy verification nudge |

Per-task experiment details are logged in [eval/experiments.md](eval/experiments.md).

---

## 5. Regression Tests, Integrity & Security Verification

Automated test suites (211 total checks, verified passing):

- Phase 3 (independent MCP validation): **104 / 104 PASS, 0 failed**
- Phase 4 (`tests/test_phase4_agent.py`): **13 / 13 OK**
- Phase 5 (`tests/test_phase5_rca.py`): **17 / 17 OK** (includes 10/10 live sample RCA, `audit_changes=0`)
- Phase 6 (`tests/test_phase6_safety.py`): **24 / 24 OK**
- Phase 7 (`tests/test_phase7_memory.py`): **16 / 16 OK**
- Phase 8 (`tests/test_phase8_cli_eval.py`): **10 / 10 OK**
- Phase 9 (`tests/test_phase9_integration.py`): **27 / 27 OK** (includes `test_27` for the `E10` nudge)

Protected file SHA-256 hashes (unchanged since Phase 2):

- `data/backend.py`: `35B39CCC15D50496AAF5D22DE59CB509612EDEDBF13AB3123654D69BA606BDAB`
- `data/score.py`: `D26444BFD5043BD4D56A6B869D99FB42270B5D156DA153CC2ED43B6F545925F7`
- `data/ops.db`: `20EA8700C444769672E3E9DA33404D18A9E1E89CD2AF905FB1FEBE0BB3F72AFC`

Repository hygiene:

- `.gitignore` excludes `.env`, `data/`, `traces/`, `traces/sessions/`, and `traces/safety_audit.jsonl`.
- No API keys, credentials, database copies, or runtime traces are tracked in git.
- Phase 9 verified CLI startup (`chat.py --help`, `run_tasks.py --help`, `eval/evaluate.py --help`) and `tests/test_phase9_integration.py` (26/26 at that time) from an isolated copy; a fresh network `pip install -r requirements.txt` was not re-executed.

---

## 6. Deliverables Status

- [x] `server/` (`__init__.py`, `__main__.py`, `tools.py`, `resources.py`, `prompts.py`)
- [x] `agent/` (`config.py`, `planner.py`, `mcp_client.py`, `gemini_client.py`, `evidence.py`, `rca.py`, `investigation.py`, `safety.py`, `memory.py`, `tracing.py`, `core.py`)
- [x] `chat.py`, `run_tasks.py`, `requirements.txt`, `.env.example`, `.gitignore`
- [x] `eval/` (`test_set.json`, `evaluate.py`, `experiments.md`)
- [x] `tests/` (`test_phase4_agent.py` through `test_phase9_integration.py`)
- [x] `README.md`, `docs/DEMO_SCRIPT.md`, `docs/VIVA_QA.md`, `FINAL_SUBMISSION_REPORT.md`
- [ ] Record the <=5-minute demo video using `docs/DEMO_SCRIPT.md` and add the link to `README.md`
- [ ] Confirm GitHub repository naming (`capstone-2-veldra-project-` vs the PDF template `genai-nexus-capstone2-<yourfirstname>`)

---

## 7. Production-Readiness Assessment & Limitations

- **Capstone readiness:** Ready, pending the demo video link and repo-name confirmation.
- **Enterprise production readiness:** Not production-ready. Real production use would require SSO/OIDC authentication instead of `--user`, cross-process DB locking and approval TTLs in the backend, secret management (Vault/KMS), distributed session and audit storage, SLA-backed LLM quotas, observability dashboards, and security testing.
- **Evaluation caveats:** `E01`–`E09` were not re-run after the Phase 10 `E10` verification nudge (the nudge only fires when a production alert has no existing incident). Sequential 10-task runs on free-tier Gemini take ~7–8 minutes, and each `respond()` spawns a fresh `python -m server` process (~1–2 s overhead) for clean isolation.
