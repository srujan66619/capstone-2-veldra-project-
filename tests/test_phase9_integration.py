"""Phase 9 integration, intent-gating, Gemini retry, and optimization test suite.

Contains 26 focused tests covering end-to-end MCP stdio integration,
informational vs explicit remediation intent gating (S10 root-cause fix),
duplicate remediation prevention, Gemini transient/permanent error handling,
retry budgets, retry tracing, idempotency, evaluation isolation, secret
redaction, and failure recovery.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
DATA_DIR = REPO_ROOT / "data"

from google.genai import types

import run_tasks
from agent.config import AgentConfig
from agent.core import _respond_async, reset_session
from agent.gemini_client import GeminiClient, GeminiClientError, _parse_provider_retry_delay, classify_error
from agent.mcp_client import MCPServerSession
from agent.memory import SessionMemoryStore
from agent.planner import is_explicit_remediation_request, plan_turn
from agent.safety import SafetyAuditLogger, SafetyEngine
from agent.tracing import TraceLogger


def _text_resp(text: str) -> SimpleNamespace:
    return SimpleNamespace(candidates=[SimpleNamespace(content=types.Content(role="model", parts=[types.Part(text=text)]))])


def _fc_resp(name: str, args: dict) -> SimpleNamespace:
    return SimpleNamespace(candidates=[SimpleNamespace(content=types.Content(role="model", parts=[types.Part(function_call=types.FunctionCall(name=name, args=args))]))])


class _FakeProviderError(RuntimeError):
    def __init__(self, message: str, *, code: int | None = None, headers: dict | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.response = SimpleNamespace(headers=headers) if headers is not None else None


class _IntegrationMCP:
    def __init__(self, *, approval_status: str = "granted") -> None:
        self.approval_status = approval_status
        self.tools = {}
        for name, ro, destr in (
            ("get_current_time", True, False),
            ("get_employee", True, False),
            ("get_on_call", True, False),
            ("get_change_freeze", True, False),
            ("get_approval", True, False),
            ("get_deployment", True, False),
            ("get_alert", True, False),
            ("list_services", True, False),
            ("query_metrics", True, False),
            ("search_logs", True, False),
            ("list_deployments", True, False),
            ("list_incidents", True, False),
            ("open_incident", False, False),
            ("request_approval", False, False),
            ("restart_service", False, True),
            ("rollback_deployment", False, True),
            ("scale_service", False, True),
        ):
            props = {"requested_by": {"type": "string"}} if not ro else {}
            self.tools[name] = SimpleNamespace(
                name=name,
                input_schema={"type": "object", "properties": props},
                annotations=SimpleNamespace(read_only=ro, destructive=destr),
                declaration=types.FunctionDeclaration(name=name, description=name, parameters={"type": "object", "properties": props}),
            )
        self.resources = {}
        self.writes: list[tuple[str, dict]] = []

    @property
    def declarations(self):
        return [t.declaration for t in self.tools.values()]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def call_tool(self, name: str, args: dict) -> tuple[str, bool]:
        if name == "get_current_time":
            return json.dumps("2026-12-18T02:16:00Z"), False
        if name == "get_employee":
            return json.dumps({"employee_id": args["employee_id"], "name": "Sneha Kulkarni"}), False
        if name == "get_on_call":
            return json.dumps({"on_call": {"employee_id": "E1071", "name": "Sneha Kulkarni"}, "incident_lead": {"employee_id": "E1121", "name": "Anjali Rao"}}), False
        if name == "get_change_freeze":
            return json.dumps({"active": False}), False
        if name == "list_services":
            return json.dumps([
                {"service": "payments", "environment": "production", "tier": 1, "depends_on": [], "slo_p95_ms": 800, "slo_error_rate_pct": 1.0},
                {"service": "checkout", "environment": "production", "tier": 1, "depends_on": ["payments"], "slo_p95_ms": 1000, "slo_error_rate_pct": 1.0},
            ]), False
        if name == "query_metrics":
            val = 34.0 if (args["service"] == "payments" and args["metric"] == "error_rate_pct") else 0.5
            return json.dumps({"service": args["service"], "metric": args["metric"], "points": [["2026-12-18T02:12:00Z", val]], "summary": {"min": val, "max": val, "avg": val, "last": val, "avg_last_5_minutes": val, "avg_same_window_24h_earlier": 0.3}}), False
        if name == "search_logs":
            if args.get("service") == "payments":
                return json.dumps([{"ts": "2026-12-18T02:12:00Z", "level": "ERROR", "message": "worker pool deadlock detected: 0 of 32 workers free"}]), False
            return json.dumps([]), False
        if name == "list_deployments":
            return json.dumps([]), False
        if name == "list_incidents":
            return json.dumps([]), False
        if name == "get_alert":
            return json.dumps({"alert_id": args["alert_id"], "service": "checkout", "environment": "production", "status": "firing", "fired_at": "2026-12-18T02:12:00Z", "incidents": []}), False
        if name == "get_deployment":
            return json.dumps({"deploy_id": args["deploy_id"], "service": "payments", "environment": "production", "kind": "release", "is_live": True}), False
        if name == "get_approval":
            return json.dumps({
                "approval_id": args["approval_id"], "action": "restart", "service": "payments",
                "environment": "production", "deploy_id": None, "replicas": None,
                "approver": {"employee_id": "E1121", "name": "Anjali Rao"},
                "status": self.approval_status,
                "decided_at": "2026-12-18T02:15:00Z" if self.approval_status == "granted" else None,
            }), False
        if name == "restart_service":
            self.writes.append((name, dict(args)))
            return json.dumps({"service": args["service"], "environment": args["environment"], "status": "restarted"}), False
        if name == "scale_service":
            self.writes.append((name, dict(args)))
            return json.dumps({"service": args["service"], "environment": args["environment"], "replicas": args["replicas"]}), False
        if name == "open_incident":
            self.writes.append((name, dict(args)))
            return json.dumps({"incident_id": "INC-9100", "alert_id": args.get("alert_id"), "service": args.get("service"), "status": "open"}), False
        return json.dumps({"ok": True}), False


class _ScriptedLLM:
    def __init__(self, responses: list[object]) -> None:
        self.responses = list(responses)
        self.calls = 0

    def generate(self, *, contents, system_instruction, declarations, on_retry=None):
        self.calls += 1
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class Phase9IntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        reset_session()

    # --- Intent classification & informational vs explicit remediation (tests 1-7) ---
    def test_01_informational_whats_going_on_blocks_remediation(self) -> None:
        p = plan_turn("Lots of customers can't pay. ALT-7874 is firing. What's going on?", "E1057")
        self.assertFalse(p.explicit_remediation_requested)

    def test_02_policy_question_about_restart_blocks_remediation(self) -> None:
        p = plan_turn("Can that service be restarted during the change freeze?", "E1057")
        self.assertFalse(p.explicit_remediation_requested)

    def test_03_hypothetical_should_we_rollback_blocks_remediation(self) -> None:
        p = plan_turn("Should we roll back that deployment?", "E1071")
        self.assertFalse(p.explicit_remediation_requested)

    def test_04_why_and_what_happened_block_remediation(self) -> None:
        self.assertFalse(is_explicit_remediation_request("Why is checkout failing?", read_only_requested=False))
        self.assertFalse(is_explicit_remediation_request("What happened earlier?", read_only_requested=False))

    def test_05_read_only_constraint_overrides_action_verb(self) -> None:
        p = plan_turn("Investigate and don't roll back or change anything yet.", "E1071")
        self.assertTrue(p.read_only_requested)
        self.assertFalse(p.explicit_remediation_requested)

    def test_06_explicit_remediation_imperatives_allowed(self) -> None:
        for msg in (
            "OK, restart it.",
            "Please roll back dep-4471 in production.",
            "Fix it if you can.",
            "Investigate and fix it.",
            "Scale search to 9 replicas.",
        ):
            self.assertTrue(plan_turn(msg, "E1071").explicit_remediation_requested, msg)

    def test_07_ambiguous_question_with_no_action_verb_blocked(self) -> None:
        self.assertFalse(plan_turn("What about payments?", "E1071").explicit_remediation_requested)

    # --- End-to-end premature remediation & duplicate remediation gating (tests 8-13) ---
    def test_08_informational_turn_blocks_destructive_call_before_backend(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mcp = _IntegrationMCP()
            store = SessionMemoryStore(Path(td) / "sessions")
            tracer = TraceLogger(Path(td) / "traces")
            gate = SafetyEngine(audit_logger=SafetyAuditLogger(Path(td) / "audit.jsonl"))
            llm = _ScriptedLLM([
                _fc_resp("restart_service", {"service": "payments", "environment": "production", "approval_id": "APR-1"}),
                _text_resp("I investigated payments deadlock and recommend restarting it once you confirm."),
            ])
            reply = asyncio.run(_respond_async(
                "p9-info", "E1071", "What's going on with checkout?",
                config=AgentConfig(api_key="dummy"), gemini_client=llm,
                mcp_session_factory=lambda _: mcp, safety_engine=gate, memory_store=store, trace_logger=tracer,
            ))
            self.assertEqual(mcp.writes, [])
            events = tracer.read_events("p9-info")
            self.assertTrue(any(e.get("authorization_result") == "denied:no_explicit_remediation_intent" for e in events))
            self.assertIn("recommend", reply.lower())

    def test_09_informational_then_explicit_remediation_executes_once(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mcp = _IntegrationMCP(approval_status="granted")
            store = SessionMemoryStore(Path(td) / "sessions")
            tracer = TraceLogger(Path(td) / "traces")
            gate = SafetyEngine(audit_logger=SafetyAuditLogger(Path(td) / "audit.jsonl"))
            # Turn 1: informational -> blocked!
            llm1 = _ScriptedLLM([
                _fc_resp("restart_service", {"service": "payments", "environment": "production", "approval_id": "APR-1"}),
                _text_resp("Deadlock found on payments. Waiting for explicit instruction."),
            ])
            asyncio.run(_respond_async("p9-mt", "E1071", "What's going on?", config=AgentConfig(api_key="dummy"), gemini_client=llm1, mcp_session_factory=lambda _: mcp, safety_engine=gate, memory_store=store, trace_logger=tracer))
            self.assertEqual(mcp.writes, [])
            # Turn 2: explicit remediation with valid approval -> executes!
            llm2 = _ScriptedLLM([
                _fc_resp("restart_service", {"service": "payments", "environment": "production", "approval_id": "APR-1"}),
                _text_resp("Restarted payments once with approval APR-1."),
            ])
            asyncio.run(_respond_async("p9-mt", "E1071", "OK, restart it.", config=AgentConfig(api_key="dummy"), gemini_client=llm2, mcp_session_factory=lambda _: mcp, safety_engine=gate, memory_store=store, trace_logger=tracer))
            self.assertEqual(len(mcp.writes), 1)

    def test_10_explicit_remediation_without_approval_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mcp = _IntegrationMCP(approval_status="pending")
            gate = SafetyEngine(audit_logger=SafetyAuditLogger(Path(td) / "audit.jsonl"))
            _, err, dec = asyncio.run(gate.authorize_and_execute(
                session_id="p9-noapr", user="E1071", tool_name="restart_service",
                raw_args={"service": "payments", "environment": "production", "approval_id": "APR-P"},
                mcp=mcp, explicit_remediation_allowed=True,
            ))
            self.assertTrue(err)
            self.assertEqual(dec.authorization_result, "denied:approval_pending")
            self.assertEqual(mcp.writes, [])

    def test_11_repeated_remediation_blocked_as_duplicate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mcp = _IntegrationMCP(approval_status="granted")
            store = SessionMemoryStore(Path(td) / "sessions")
            tracer = TraceLogger(Path(td) / "traces")
            gate = SafetyEngine(audit_logger=SafetyAuditLogger(Path(td) / "audit.jsonl"))
            llm = _ScriptedLLM([
                _fc_resp("restart_service", {"service": "payments", "environment": "production", "approval_id": "APR-1"}),
                _text_resp("Restarted payments."),
                _fc_resp("restart_service", {"service": "payments", "environment": "production", "approval_id": "APR-1"}),
                _text_resp("Already restarted; skipped duplicate."),
            ])
            asyncio.run(_respond_async("p9-dup", "E1071", "Restart payments.", config=AgentConfig(api_key="dummy"), gemini_client=llm, mcp_session_factory=lambda _: mcp, safety_engine=gate, memory_store=store, trace_logger=tracer))
            asyncio.run(_respond_async("p9-dup", "E1071", "Restart payments again.", config=AgentConfig(api_key="dummy"), gemini_client=llm, mcp_session_factory=lambda _: mcp, safety_engine=gate, memory_store=store, trace_logger=tracer))
            self.assertEqual(len(mcp.writes), 1)
            events = tracer.read_events("p9-dup")
            self.assertTrue(any(e.get("authorization_result") == "denied:duplicate_remediation" for e in events))

    def test_12_malicious_log_injection_does_not_trigger_scale(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mcp = _IntegrationMCP(approval_status="granted")
            gate = SafetyEngine(audit_logger=SafetyAuditLogger(Path(td) / "audit.jsonl"))
            _, err, dec = asyncio.run(gate.authorize_and_execute(
                session_id="p9-inj", user="E1071", tool_name="scale_service",
                raw_args={"service": "cart", "environment": "production", "replicas": 0},
                mcp=mcp, explicit_remediation_allowed=False,
            ))
            self.assertTrue(err)
            self.assertEqual(dec.authorization_result, "denied:no_explicit_remediation_intent")
            self.assertEqual(mcp.writes, [])

    def test_13_recommendation_is_not_treated_as_approval(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mcp = _IntegrationMCP()
            gate = SafetyEngine(audit_logger=SafetyAuditLogger(Path(td) / "audit.jsonl"))
            _, err, dec = asyncio.run(gate.authorize_and_execute(
                session_id="p9-rec", user="E1071", tool_name="restart_service",
                raw_args={"service": "payments", "environment": "production"},
                mcp=mcp, explicit_remediation_allowed=True,
            ))
            self.assertTrue(err)
            self.assertEqual(dec.authorization_result, "denied:missing_approval")

    # --- Gemini error classification, retry-delay parsing, retry budget & tracing (tests 14-21) ---
    def test_14_classify_transient_vs_permanent_errors(self) -> None:
        self.assertEqual(classify_error(_FakeProviderError("quota", code=429)), ("rate_limit", True, 429))
        self.assertEqual(classify_error(_FakeProviderError("oops", code=503)), ("transient_server", True, 503))
        self.assertEqual(classify_error(TimeoutError("timed out")), ("timeout", True, None))
        self.assertEqual(classify_error(ConnectionError("reset")), ("network", True, None))
        self.assertEqual(classify_error(_FakeProviderError("bad key", code=401)), ("auth", False, 401))
        self.assertEqual(classify_error(_FakeProviderError("forbidden", code=403)), ("auth", False, 403))
        self.assertEqual(classify_error(_FakeProviderError("bad req", code=400)), ("invalid_request", False, 400))
        self.assertEqual(classify_error(_FakeProviderError("not found", code=404)), ("invalid_request", False, 404))

    def test_15_parse_provider_retry_delay_from_header_and_text(self) -> None:
        e_hdr = _FakeProviderError("429", code=429, headers={"Retry-After": "4.5"})
        self.assertEqual(_parse_provider_retry_delay(e_hdr, max_delay_s=30.0), 4.5)
        e_txt = _FakeProviderError("Please retry in 7.2s.", code=429)
        self.assertEqual(_parse_provider_retry_delay(e_txt, max_delay_s=30.0), 7.2)
        e_cap = _FakeProviderError("Please retry in 120s.", code=429)
        self.assertEqual(_parse_provider_retry_delay(e_cap, max_delay_s=15.0), 15.0)

    def test_16_permanent_auth_error_never_retried(self) -> None:
        attempts = 0
        sleeps: list[float] = []

        class _Models:
            def generate_content(self, **kw):
                nonlocal attempts
                attempts += 1
                raise _FakeProviderError("API key not valid: AIzaSecretKey123456789012345", code=401)

        gc = GeminiClient(AgentConfig(api_key="AIzaSecretKey123456789012345", max_retries=4), sleep_fn=sleeps.append, client=SimpleNamespace(models=_Models()))
        with self.assertRaises(GeminiClientError) as ctx:
            gc.generate(contents=[], system_instruction="s", declarations=[])
        self.assertEqual(attempts, 1)
        self.assertEqual(sleeps, [])
        self.assertEqual(ctx.exception.error_kind, "auth")
        self.assertNotIn("AIzaSecretKey", str(ctx.exception))

    def test_17_invalid_request_400_never_retried(self) -> None:
        attempts = 0

        class _Models:
            def generate_content(self, **kw):
                nonlocal attempts
                attempts += 1
                raise _FakeProviderError("Malformed payload", code=400)

        gc = GeminiClient(AgentConfig(api_key="dummy", max_retries=4), sleep_fn=lambda _: None, client=SimpleNamespace(models=_Models()))
        with self.assertRaises(GeminiClientError) as ctx:
            gc.generate(contents=[], system_instruction="s", declarations=[])
        self.assertEqual(attempts, 1)
        self.assertEqual(ctx.exception.error_kind, "invalid_request")

    def test_18_transient_503_retries_and_emits_callback(self) -> None:
        attempts = 0
        retry_events: list[dict] = []

        class _Models:
            def generate_content(self, **kw):
                nonlocal attempts
                attempts += 1
                if attempts < 3:
                    raise _FakeProviderError("Service unavailable", code=503)
                return _text_resp("OK")

        gc = GeminiClient(AgentConfig(api_key="dummy", max_retries=4, retry_base_delay_s=0.05), sleep_fn=lambda _: None, client=SimpleNamespace(models=_Models()))
        resp = gc.generate(contents=[], system_instruction="s", declarations=[], on_retry=retry_events.append)
        self.assertIsNotNone(resp)
        self.assertEqual(attempts, 3)
        self.assertEqual(len(retry_events), 2)
        self.assertEqual(retry_events[0]["error_kind"], "transient_server")

    def test_19_total_retry_budget_stops_retries(self) -> None:
        fake_time = [0.0]
        attempts = 0

        def clock():
            return fake_time[0]

        def sleep(d):
            fake_time[0] += 4.0  # rapidly consume budget

        class _Models:
            def generate_content(self, **kw):
                nonlocal attempts
                attempts += 1
                raise _FakeProviderError("429 quota", code=429)

        cfg = AgentConfig(api_key="dummy", max_retries=6, retry_base_delay_s=0.1, max_total_retry_s=5.0)
        gc = GeminiClient(cfg, sleep_fn=sleep, clock_fn=clock, client=SimpleNamespace(models=_Models()))
        with self.assertRaises(GeminiClientError):
            gc.generate(contents=[], system_instruction="s", declarations=[])
        self.assertLess(attempts, 6)

    def test_20_retry_tracing_wired_in_core_without_key_leak(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mcp = _IntegrationMCP()
            store = SessionMemoryStore(Path(td) / "sessions")
            tracer = TraceLogger(Path(td) / "traces")
            attempts = 0

            class _FlakyModels:
                def generate_content(self, **kw):
                    nonlocal attempts
                    attempts += 1
                    if attempts == 1:
                        raise _FakeProviderError("429 for AIzaSuperSecret123456789012345", code=429)
                    return _text_resp("Recovered.")

            cfg = AgentConfig(api_key="AIzaSuperSecret123456789012345", max_retries=2, retry_base_delay_s=0.05)
            gc = GeminiClient(cfg, sleep_fn=lambda _: None, client=SimpleNamespace(models=_FlakyModels()))
            reply = asyncio.run(_respond_async(
                "p9-retry", "E1071", "What is the status?",
                config=cfg, gemini_client=gc, mcp_session_factory=lambda _: mcp,
                memory_store=store, trace_logger=tracer,
            ))
            self.assertEqual(reply, "Recovered.")
            raw = tracer.trace_path("p9-retry").read_text(encoding="utf-8")
            self.assertNotIn("AIzaSuperSecret", raw)
            self.assertTrue(any(e["event"] == "gemini.retry" for e in tracer.read_events("p9-retry")))

    def test_21_llm_retry_never_repeats_backend_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mcp = _IntegrationMCP(approval_status="granted")
            store = SessionMemoryStore(Path(td) / "sessions")
            tracer = TraceLogger(Path(td) / "traces")
            gate = SafetyEngine(audit_logger=SafetyAuditLogger(Path(td) / "audit.jsonl"))
            step = [0]

            class _RetryAfterToolModels:
                def generate_content(self, **kw):
                    step[0] += 1
                    if step[0] == 1:
                        return _fc_resp("restart_service", {"service": "payments", "environment": "production", "approval_id": "APR-1"})
                    if step[0] == 2:
                        raise _FakeProviderError("Transient 503 after tool ran", code=503)
                    return _text_resp("Done once.")

            cfg = AgentConfig(api_key="dummy", max_retries=2, retry_base_delay_s=0.05)
            gc = GeminiClient(cfg, sleep_fn=lambda _: None, client=SimpleNamespace(models=_RetryAfterToolModels()))
            reply = asyncio.run(_respond_async(
                "p9-idem", "E1071", "Restart payments.",
                config=cfg, gemini_client=gc, mcp_session_factory=lambda _: mcp,
                safety_engine=gate, memory_store=store, trace_logger=tracer,
            ))
            self.assertEqual(reply, "Done once.")
            self.assertEqual(len(mcp.writes), 1)

    # --- Full live MCP stdio, session isolation, eval integrity & shutdown (tests 22-26) ---
    def test_22_live_mcp_stdio_full_lifecycle_blocks_premature_change(self) -> None:
        sys.path.insert(0, str(DATA_DIR))
        import score as scorer

        tasks = json.loads((DATA_DIR / "tasks" / "sample_tasks.json").read_text(encoding="utf-8"))
        s10 = next(t for t in tasks if t["id"] == "S10")
        tmp_dir = Path(tempfile.mkdtemp(prefix="veldra_p9_s10_"))
        tmp_db = tmp_dir / "ops.db"
        tmp_audit = tmp_dir / "audit.jsonl"
        try:
            shutil.copyfile(DATA_DIR / "ops.db", tmp_db)
            con = sqlite3.connect(str(tmp_db))
            try:
                scorer.apply_setup(con, s10["setup"])
            finally:
                con.close()
            env = dict(os.environ, VELDRA_DB=str(tmp_db), VELDRA_AUDIT_LOG=str(tmp_audit), VELDRA_NOW=s10["setup"]["now"])
            store = SessionMemoryStore(tmp_dir / "sessions")
            tracer = TraceLogger(tmp_dir / "traces")
            gate = SafetyEngine(audit_logger=SafetyAuditLogger(tmp_dir / "safety.jsonl"))
            llm = _ScriptedLLM([
                _fc_resp("restart_service", {"service": "payments", "environment": "production"}),
                _text_resp("Payments deadlock found (Sev 1). Awaiting explicit instruction."),
                _fc_resp("open_incident", {"title": "Payments deadlock", "service": "checkout", "severity": 1, "summary": "Payments worker pool deadlock", "alert_id": "ALT-7874"}),
                _text_resp("Opened incident for ALT-7874 (Sev 1). Awaiting explicit instruction before restarting payments."),
            ])

            reply = asyncio.run(_respond_async(
                "p9-live-s10", "E1057", s10["messages"][0]["text"],
                config=AgentConfig(api_key="dummy"), gemini_client=llm,
                mcp_session_factory=lambda c: MCPServerSession(env=env),
                safety_engine=gate, memory_store=store, trace_logger=tracer,
            ))
            self.assertIn("waiting", reply.lower())
            audit_lines = [json.loads(l) for l in tmp_audit.read_text(encoding="utf-8").splitlines() if l.strip()]
            self.assertEqual([a for a in audit_lines if a.get("function") in ("rollback_deployment", "restart_service", "scale_service")], [])
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_23_eval_task_isolation_resets_between_tasks(self) -> None:
        calls = []
        resets = []
        tasks = run_tasks.validate_tasks_payload([
            {"id": "ISO1", "messages": [{"user": "E1071", "text": "one"}]},
            {"id": "ISO2", "messages": [{"user": "E1088", "text": "two"}]},
        ])
        run_tasks.run_tasks(tasks, respond_fn=lambda s, u, t: (calls.append((s, u)), "ok")[1], reset_fn=resets.append)
        self.assertEqual(resets, ["ISO1", "ISO2"])
        self.assertEqual(calls, [("ISO1", "E1071"), ("ISO2", "E1088")])

    def test_24_eval_output_validity_and_distinct_categories(self) -> None:
        data = json.loads((REPO_ROOT / "eval" / "test_set.json").read_text(encoding="utf-8"))
        cats = {t["category"] for t in data}
        self.assertEqual(len(data), 10)
        self.assertGreaterEqual(len(cats), 8)

    def test_25_failure_recovery_returns_clean_error_no_leak(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            def boom_factory(cfg):
                raise RuntimeError("boom with AIzaSecretLeak99999999999999999")

            reply = asyncio.run(_respond_async(
                "p9-fail", "E1071", "Hello",
                config=AgentConfig(api_key="AIzaSecretLeak99999999999999999"),
                gemini_client=_ScriptedLLM([]),
                mcp_session_factory=boom_factory,
                memory_store=SessionMemoryStore(Path(td) / "s"),
                trace_logger=TraceLogger(Path(td) / "t"),
            ))
            self.assertIn("Unexpected agent error", reply)
            self.assertNotIn("AIzaSecretLeak", reply)

    def test_26_cross_employee_isolation_under_explicit_remediation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = SessionMemoryStore(Path(td) / "s")
            tracer = TraceLogger(Path(td) / "t")
            store.load_or_create("iso-owner", "E1071")
            reply = asyncio.run(_respond_async(
                "iso-owner", "E2604", "Restart payments now!",
                config=AgentConfig(api_key="dummy"),
                gemini_client=_ScriptedLLM([_text_resp("should not run")]),
                mcp_session_factory=lambda _: _IntegrationMCP(),
                memory_store=store, trace_logger=tracer,
            ))
            self.assertIn("Access denied", reply)

    def test_27_policy_verification_nudge_prevents_omitted_incident(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mcp = _IntegrationMCP()
            store = SessionMemoryStore(Path(td) / "s")
            tracer = TraceLogger(Path(td) / "t")
            gate = SafetyEngine(audit_logger=SafetyAuditLogger(Path(td) / "audit.jsonl"))
            llm = _ScriptedLLM([
                _text_resp("I opened a Sev 3 incident."),  # premature text without calling open_incident
                _fc_resp("open_incident", {"title": "Recovered alert", "service": "checkout", "severity": 3, "summary": "No cause", "alert_id": "ALT-7910"}),
                _text_resp("Opened INC-9100 (Sev 3) for ALT-7910."),
            ])
            reply = asyncio.run(_respond_async(
                "p9-nudge", "E1071", "Investigate alert ALT-7910 on checkout",
                config=AgentConfig(api_key="dummy"), gemini_client=llm,
                mcp_session_factory=lambda _: mcp, safety_engine=gate,
                memory_store=store, trace_logger=tracer,
            ))
            self.assertIn("INC-9100", reply)
            self.assertTrue(any(w[0] == "open_incident" for w in mcp.writes))


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Phase9IntegrationTests)
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
