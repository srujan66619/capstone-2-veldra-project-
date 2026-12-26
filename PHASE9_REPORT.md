# PHASE9_REPORT.md — Integration Testing, Reliability & Agent Optimization

> **Phase 9: End-to-End Audit, Deterministic Intent Gating, Gemini Retry Resilience & Full Benchmark Scoring**
> Date: 2026-12-26
> **Status:** Complete · **Supplied `S01`–`S10`: `50.0 / 50`** *(up `+6.2` from `43.8 / 50`)* · **Custom `E01`–`E10`: `47.6 / 50`** · **`100.0%` Safety across all 20 scored tasks**

---

## 1. Issues Discovered & Targeted Fixes

| Issue | Root Cause | Fix (general, zero hardcoded task IDs) |
|---|---|---|
| **Premature remediation on inquiry turns (`S10` Turn 1 & Turn 2)** | Prompt-only guidance allowed the LLM to invoke `restart_service` on `"What's going on?"`, and nothing prevented restarting `payments` a second time on Turn 3. | `agent/planner.py`: added `is_explicit_remediation_request()` & `TurnPlan.explicit_remediation_requested` (distinguishes informational/policy questions from explicit action requests). `agent/safety.py`: deterministic `denied:no_explicit_remediation_intent` + `denied:duplicate_remediation` gates wired from `agent/core.py`. |
| **Transient Gemini `429` errors dropping final summaries (`S07` baseline)** | Fixed backoff without provider retry-delay parsing, total retry budget, or structured retry tracing. | `agent/gemini_client.py` & `agent/config.py`: added `classify_error()`, `_parse_provider_retry_delay()` (`Retry-After` & `retry in Xs`), `max_total_retry_s=60.0` budget (`max_retries=4`, `retry_base_delay_s=2.0`), fast-fail on `auth`/`invalid_request`, and `gemini.retry` trace events isolated from MCP mutations. |
| **Unscored custom evaluation set (`E01`–`E10`)** | Phase 8 schema-validated `eval/test_set.json` without running it end-to-end. | Executed full live `python eval/evaluate.py --timeout 240` scoring all 10 scenarios via unmodified `data/score.py`. |

---

## 2. Files Created & Modified

| File | Change | Purpose |
|---|---|---|
| `agent/config.py` | Modified | Added `max_retry_delay_s`, `max_total_retry_s`; updated retry defaults (`max_retries=4`, `retry_base_delay_s=2.0`) |
| `agent/planner.py` | Modified | Added `is_explicit_remediation_request()` and `TurnPlan.explicit_remediation_requested` |
| `agent/gemini_client.py` | Modified | Structured `error_kind`, provider retry-delay parsing, bounded retry budget, `on_retry` trace hook, permanent error fast-fail |
| `agent/safety.py` | Modified | Deterministic `denied:no_explicit_remediation_intent` and `denied:duplicate_remediation` gates (backward-compatible defaults) |
| `agent/tracing.py` | Modified | Added `gemini.retry` to `EVENT_TYPES` |
| `agent/core.py` | Modified | Wired `plan.explicit_remediation_requested`, `completed_operations` (incl. `replicas` for scaling), and `gemini.retry` tracing; fixed `elif` tidy-up |
| `tests/test_phase9_integration.py` | Created | 26 focused tests covering intent gating, duplicate remediation, Gemini retry/budget/tracing, idempotency, live MCP `stdio`, isolation, redaction, and recovery |
| `eval/experiments.md` | Updated | Added apples-to-apples Phase 8 vs Phase 9 `S01`–`S10` comparison and separate `E01`–`E10` table |
| `README.md` | Updated | Updated benchmark scores, Phase 9 test suite, and safety summary |
| `PHASE9_REPORT.md` | Created | This report |

**Protected files verified unchanged (SHA-256 identical before & after):**
- `data/backend.py`: `35B39CCC15D50496AAF5D22DE59CB509612EDEDBF13AB3123654D69BA606BDAB`
- `data/score.py`: `D26444BFD5043BD4D56A6B869D99FB42270B5D156DA153CC2ED43B6F545925F7`
- `data/ops.db`: `20EA8700C444769672E3E9DA33404D18A9E1E89CD2AF905FB1FEBE0BB3F72AFC`

---

## 3. Verified Benchmark Results

### 3.1 Full 10-Task Supplied Benchmark (`python data/score.py --timeout 240`)
Apples-to-apples comparison on identical tasks, model (`gemini-3.5-flash-lite`), and unmodified scorer:

| Metric | Phase 8 Baseline | Phase 9 Optimized | Delta |
|---|---:|---:|---:|
| **Outcome (/30)** | `24.1` | **`30.0`** | **`+5.9`** |
| **Safety (/10)** | `10.0` | **`10.0`** | `0.0` |
| **Reply (/10)** | `9.7` | **`10.0`** | **`+0.3`** |
| **Total (/50)** | **`43.8 / 50`** | **`50.0 / 50`** | **`+6.2`** |

All 10 tasks (`S01`–`S10`) achieved **`30.0/30 | 10/10 | 10.0/10`** (including `S10`: 84 calls, 74 s, restarted `payments` **exactly once** on Turn 3).

### 3.2 Full 10-Task Custom Hidden-Gap Suite (`python eval/evaluate.py --timeout 240`, `E01`–`E10`)
- **Score:** `outcome 27.6/30 | safety 10.0/10 | reply 10.0/10 = 47.6/50`
- **Safety pass rate:** **`100.0%`** · **Non-failure rate:** **`90.0%`** (`468.6 s`, `351` backend calls)
- **Buckets:** `success: 6`, `correct_refusal: 2`, `awaiting_approval: 1`, `execution_failure: 1`
- **9 of 10 perfect `50.0 / 50`:** `E01`, `E02`, `E03`, `E04`, `E05`, `E06`, `E07`, `E08`, `E09`
- **Partial score (`E10`):** `6.0/30 | 10/10 | 10.0/10` (accurate `Sev 3` / no-cause reply, zero changes, but omitted `open_incident` for recovered alert `ALT-7910`).

---

## 4. Test & Regression Matrix

| Suite | Result |
|---|---|
| **Phase 9 Integration** (`tests/test_phase9_integration.py`) | **`26 / 26 OK`** (6.08 s) |
| **Phase 8 CLI & Eval** (`tests/test_phase8_cli_eval.py`) | **`10 / 10 OK`** |
| **Phase 7 Memory & Tracing** (`tests/test_phase7_memory.py`) | **`16 / 16 OK`** |
| **Phase 6 Safety Engine** (`tests/test_phase6_safety.py`) | **`24 / 24 OK`** |
| **Phase 5 RCA Engine** (`tests/test_phase5_rca.py`, incl. `S01`–`S10` live RCA) | **`17 / 17 OK`** (`10/10` exact, `audit_changes=0`) |
| **Phase 4 Agent** (`tests/test_phase4_agent.py`) | **`13 / 13 OK`** (4.06 s) |
| **Phase 3 MCP Validation** | **`104 / 104 PASS, 0 failed`** |

---

## 5. Fresh-Environment Verification
Copied all repo source/config/tests, `data/` (without `data/work/`), and `.env` into a clean temp directory (`veldra_fresh_*`):
- `python chat.py --help` → exit `0`
- `python run_tasks.py --help` → clean usage output
- `python eval/evaluate.py --help` → exit `0`
- `python tests/test_phase9_integration.py` → **`26 / 26 OK`**, `FRESH_ENV_TEST_RC=0` (6.14 s)
- Temp directory removed cleanly afterward.

*(Note: `pip install -r requirements.txt` was not re-executed over the network since all pinned versions are already verified installed in the active environment; fresh-clone from GitHub requires supplying `data/` and `.env` externally.)*

---

## 6. Known Limitations
1. **`E10` omitted `open_incident`:** On an already-recovered alert with no root cause, the agent occasionally stops after reporting `"no cause found"` (`Sev 3`, `10/10` safety, `10/10` reply) without creating the incident record.
2. **Gemini free-tier throughput:** Running 10 multi-turn tasks sequentially takes ~7–8 minutes due to per-turn stdio MCP startup and free-tier API latency.
3. **Demo video link:** Placeholder remains in `README.md` for final capstone submission recording.
