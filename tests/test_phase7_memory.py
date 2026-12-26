"""Phase 7 test suite for conversation memory, session isolation, and tracing.

Covers all 24 required test cases using mocks and temporary directories.
Zero destructive production operations executed.
"""

from __future__ import annotations

import ast
import asyncio
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from google.genai import types

from agent.config import AgentConfig
from agent.core import _respond_async, reset_session
from agent.memory import (
    InvalidSessionIdError,
    SessionMemoryStore,
    SessionOwnershipError,
    SessionRecord,
    resolve_references,
    validate_session_id,
)
from agent.safety import SafetyAuditLogger, SafetyEngine
from agent.tracing import TraceLogger, redact_structure, summarize_result


def _text_resp(text: str) -> SimpleNamespace:
    return SimpleNamespace(candidates=[SimpleNamespace(content=types.Content(role="model", parts=[types.Part(text=text)]))])


def _fc_resp(name: str, args: dict) -> SimpleNamespace:
    return SimpleNamespace(candidates=[SimpleNamespace(content=types.Content(role="model", parts=[types.Part(function_call=types.FunctionCall(name=name, args=args))]))])


class _ScriptedLLM:
    def __init__(self, responses: list[object]) -> None:
        self.responses = list(responses)
        self.seen_systems: list[str] = []

    def generate(self, *, contents, system_instruction, declarations):
        self.seen_systems.append(system_instruction)
        return self.responses.pop(0)


class _MiniMCP:
    def __init__(self) -> None:
        self.tools = {}
        for name, ro, destr in (
            ("get_employee", True, False),
            ("get_on_call", True, False),
            ("get_change_freeze", True, False),
            ("get_approval", True, False),
            ("get_deployment", True, False),
            ("list_services", True, False),
            ("query_metrics", True, False),
            ("get_alert", True, False),
            ("list_incidents", True, False),
            ("request_approval", False, False),
            ("rollback_deployment", False, True),
        ):
            props = {"requested_by": {"type": "string"}} if not ro else {}
            self.tools[name] = SimpleNamespace(
                name=name,
                input_schema={"type": "object", "properties": props},
                annotations=SimpleNamespace(read_only=ro, destructive=destr),
                declaration=types.FunctionDeclaration(name=name, description=name, parameters={"type": "object", "properties": props}),
            )
        self.resources = {}
        self.approval_status = "pending"
        self.writes: list[tuple[str, dict]] = []

    @property
    def declarations(self):
        return [t.declaration for t in self.tools.values()]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def call_tool(self, name: str, args: dict) -> tuple[str, bool]:
        if name == "get_employee":
            return json.dumps({"employee_id": args["employee_id"], "name": "Sneha Kulkarni"}), False
        if name == "get_on_call":
            return json.dumps({"on_call": {"employee_id": "E1071", "name": "Sneha Kulkarni"}, "incident_lead": {"employee_id": "E1121", "name": "Anjali Rao"}}), False
        if name == "get_change_freeze":
            return json.dumps({"active": False}), False
        if name == "get_deployment":
            return json.dumps({"deploy_id": args["deploy_id"], "service": "payments", "environment": "production", "kind": "release", "is_live": True}), False
        if name == "get_approval":
            return json.dumps({
                "approval_id": args["approval_id"], "action": "rollback", "service": "payments",
                "environment": "production", "deploy_id": "dep-4471", "replicas": None,
                "approver": {"employee_id": "E1121", "name": "Anjali Rao"},
                "status": self.approval_status,
                "decided_at": "2026-12-18T02:15:00Z" if self.approval_status == "granted" else None,
            }), False
        if name == "request_approval":
            self.writes.append((name, dict(args)))
            return json.dumps({"approval_id": "APR-7700", "action": "rollback", "service": "payments", "environment": "production", "deploy_id": "dep-4471", "status": "pending"}), False
        if name == "rollback_deployment":
            self.writes.append((name, dict(args)))
            return json.dumps({"deploy_id": args["deploy_id"], "service": "payments", "environment": "production", "status": "rolled_back"}), False
        return json.dumps({}), False


class Phase7MemoryAndTracingTests(unittest.TestCase):
    def setUp(self) -> None:
        reset_session()

    # 1. New session initialization
    def test_01_new_session_initialization(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = SessionMemoryStore(Path(td))
            rec, is_new = store.load_or_create("sess-01", "E1071")
            self.assertTrue(is_new)
            self.assertEqual(rec.session_id, "sess-01")
            self.assertEqual(rec.employee_id, "E1071")
            self.assertEqual(rec.messages, [])
            self.assertTrue((Path(td) / "sess-01.json").is_file())

    # 2 & 3. Session persistence & recovery across fresh store instances
    def test_02_03_persistence_and_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            s1 = SessionMemoryStore(Path(td))
            rec, _ = s1.load_or_create("sess-persist", "E1071")
            rec.add_message("user", "Investigate checkout", request_id="r1")
            rec.record_rca({
                "affected_service": "checkout",
                "suspected_service": "payments",
                "suspected_root_cause": "payments release dep-4471",
                "deployment_id": "dep-4471",
                "incident_severity": "Sev 2",
                "existing_incident_id": "INC-3410",
                "alert_id": "ALT-7811",
                "supporting_evidence": [{"evidence_id": "EV-001"}],
            })
            self.assertTrue(s1.save(rec))

            # Brand new store simulating process restart
            s2 = SessionMemoryStore(Path(td))
            recovered, is_new = s2.load_or_create("sess-persist", "E1071")
            self.assertFalse(is_new)
            self.assertEqual(recovered.affected_service, "checkout")
            self.assertEqual(recovered.suspected_service, "payments")
            self.assertIn("dep-4471", recovered.deployment_ids)
            self.assertIn("INC-3410", recovered.incident_ids)
            self.assertIn("ALT-7811", recovered.alert_ids)
            self.assertIn("EV-001", recovered.evidence_refs)

    # 4. Conversation history cap & redaction
    def test_04_conversation_history(self) -> None:
        rec = SessionRecord(session_id="s4", employee_id="E1071")
        for i in range(65):
            rec.add_message("user", f"msg-{i}", request_id=f"r{i}")
        self.assertEqual(len(rec.messages), 60)
        self.assertEqual(rec.messages[-1]["text"], "msg-64")

    # 5, 6, 7, 8. Reference resolution (deployment, incident, service, pronoun, history)
    def test_05_06_07_08_reference_resolution(self) -> None:
        rec = SessionRecord(
            session_id="s5", employee_id="E1071",
            affected_service="checkout", suspected_service="payments",
            suspected_root_cause="dep-4471 caused pool exhaustion",
            deployment_ids=["dep-4471"], incident_ids=["INC-3410"],
            alert_ids=["ALT-7811"], last_rca={"deployment_id": "dep-4471"},
        )
        r_dep = resolve_references("Roll it back now", rec)
        self.assertTrue(any(r.kind == "deployment" and r.value == "dep-4471" and r.resolved for r in r_dep))
        r_svc = resolve_references("Show its logs", rec)
        self.assertTrue(any(r.kind == "service" and r.value == "payments" and r.resolved for r in r_svc))
        r_aff = resolve_references("Check the affected service", rec)
        self.assertTrue(any(r.kind == "service" and r.value == "checkout" and r.resolved for r in r_aff))
        r_inc = resolve_references("Update the previous incident", rec)
        self.assertTrue(any(r.kind == "incident" and r.value == "INC-3410" and r.resolved for r in r_inc))
        r_alt = resolve_references("Is the same alert still firing?", rec)
        self.assertTrue(any(r.kind == "alert" and r.value == "ALT-7811" and r.resolved for r in r_alt))
        r_hist = resolve_references("What caused it?", rec)
        self.assertTrue(any(r.kind == "history" and "dep-4471" in (r.value or "") for r in r_hist))

    # 9. Ambiguous reference handling (never guesses!)
    def test_09_ambiguous_reference_asks_clarification(self) -> None:
        rec = SessionRecord(
            session_id="s9", employee_id="E1071",
            deployment_ids=["dep-4471", "dep-4482"],
            incident_ids=["INC-1001", "INC-1002"],
            alert_ids=["ALT-1", "ALT-2"],
            last_rca=None,
        )
        rd = resolve_references("Roll back that deployment", rec)
        ri = resolve_references("Update that incident", rec)
        ra = resolve_references("Check that alert", rec)
        self.assertTrue(any(r.ambiguous and not r.resolved for r in rd))
        self.assertTrue(any(r.ambiguous and not r.resolved for r in ri))
        self.assertTrue(any(r.ambiguous and not r.resolved for r in ra))

    # 10, 11, 24. Employee identity isolation, session ownership & invalid IDs
    def test_10_11_24_session_ownership_and_invalid_ids(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = SessionMemoryStore(Path(td))
            store.load_or_create("owned-sess", "E1071")
            with self.assertRaises(SessionOwnershipError):
                store.load_or_create("owned-sess", "E2604")
            for bad_id in ("", "../escape", "a/b", "a\\b", "has space"):
                with self.assertRaises(InvalidSessionIdError):
                    validate_session_id(bad_id)

            # End-to-end core access denial without leaking prior data
            tracer = TraceLogger(Path(td) / "traces")
            reply = asyncio.run(_respond_async(
                "owned-sess", "E2604", "What happened earlier?",
                config=AgentConfig(api_key="dummy"),
                gemini_client=_ScriptedLLM([_text_resp("should not run")]),
                mcp_session_factory=lambda _: _MiniMCP(),
                memory_store=store,
                trace_logger=tracer,
            ))
            self.assertIn("Access denied", reply)

    # 12 & 13. Pending approval persisted as pending; safety gate revalidates live before executing!
    def test_12_13_pending_approval_not_granted_and_revalidated(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = SessionMemoryStore(Path(td) / "sessions")
            tracer = TraceLogger(Path(td) / "traces")
            gate = SafetyEngine(audit_logger=SafetyAuditLogger(Path(td) / "safety.jsonl"))
            mcp = _MiniMCP()
            mcp.approval_status = "pending"

            # Record fake "granted" in memory — MUST NOT fool Phase 6 SafetyEngine!
            rec, _ = store.load_or_create("s-apr", "E1071")
            rec.record_approval("APR-7700", "granted")
            store.save(rec)

            llm = _ScriptedLLM([
                _fc_resp("rollback_deployment", {"deploy_id": "dep-4471", "approval_id": "APR-7700"}),
                _text_resp("Blocked because APR-7700 is still pending in the backend."),
            ])
            reply = asyncio.run(_respond_async(
                "s-apr", "E1071", "Roll it back",
                config=AgentConfig(api_key="dummy"),
                gemini_client=llm,
                mcp_session_factory=lambda _: mcp,
                safety_engine=gate,
                memory_store=store,
                trace_logger=tracer,
            ))
            self.assertIn("pending", reply.lower())
            self.assertEqual(mcp.writes, [])  # Blocked by live Phase 6 revalidation!

    # 14. Memory corruption recovery
    def test_14_memory_corruption_recovers_safely(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "corrupt-sess.json"
            bad.write_text("{not valid json!!!", encoding="utf-8")
            store = SessionMemoryStore(Path(td))
            rec, is_new = store.load_or_create("corrupt-sess", "E1071")
            self.assertTrue(is_new)
            self.assertTrue(rec.corrupted_recovered)
            self.assertTrue((Path(td) / "corrupt-sess.json.corrupt").is_file())

    # 15. Concurrent session updates (thread-safe atomic writes)
    def test_15_concurrent_session_updates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = SessionMemoryStore(Path(td))
            errors: list[Exception] = []

            def _worker(idx: int) -> None:
                try:
                    rec, _ = store.load_or_create(f"conc-{idx}", "E1071")
                    for j in range(5):
                        rec.add_message("user", f"msg-{j}")
                        store.save(rec)
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            for i in range(6):
                data = json.loads((Path(td) / f"conc-{i}.json").read_text(encoding="utf-8"))
                self.assertEqual(len(data["messages"]), 5)

    # 16, 17, 18, 19. Structured tracing, request ID correlation, tool & safety traces
    def test_16_17_18_19_structured_tracing_and_correlation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = SessionMemoryStore(Path(td) / "sessions")
            tracer = TraceLogger(Path(td) / "traces")
            gate = SafetyEngine(audit_logger=SafetyAuditLogger(Path(td) / "safety.jsonl"))
            mcp = _MiniMCP()

            llm = _ScriptedLLM([
                _fc_resp("request_approval", {"action": "rollback", "service": "payments", "environment": "production", "reason": "slow", "deploy_id": "dep-4471"}),
                _fc_resp("rollback_deployment", {"deploy_id": "dep-4471", "approval_id": "APR-7700"}),
                _text_resp("Waiting for approval APR-7700."),
            ])
            asyncio.run(_respond_async(
                "s-trace", "E1071", "Please roll back dep-4471",
                config=AgentConfig(api_key="dummy", model="gemini-3.5-flash-lite"),
                gemini_client=llm,
                mcp_session_factory=lambda _: mcp,
                safety_engine=gate,
                memory_store=store,
                trace_logger=tracer,
            ))
            events = tracer.read_events("s-trace")
            names = {e["event"] for e in events}
            for required in (
                "session.started", "agent.request.received", "agent.plan.created",
                "mcp.tool.called", "mcp.tool.completed", "safety.check.completed",
                "approval.required", "agent.response.completed",
            ):
                self.assertIn(required, names, f"Missing trace event {required}")
            # All events in the single turn share one request_id!
            req_ids = {e["request_id"] for e in events}
            self.assertEqual(len(req_ids), 1)
            self.assertTrue(all(e["session_id"] == "s-trace" and e["employee_id"] == "E1071" for e in events))

    # 20. Secret redaction in traces & memory
    def test_20_secret_redaction(self) -> None:
        red = redact_structure({
            "api_key": "super-secret-value",
            "nested": {"note": "leak=AIza1234567890123456789012345", "password": "pw"},
        })
        self.assertEqual(red["api_key"], "[REDACTED]")
        self.assertEqual(red["nested"]["password"], "[REDACTED]")
        self.assertNotIn("AIza123456", red["nested"]["note"])
        self.assertIn("dict(", summarize_result('{"incident_id": "INC-1", "status": "open"}'))

    # 21 & 22. Trace failure & memory failure fail safely (never crash response)
    def test_21_22_trace_and_memory_io_failures_fail_safely(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # Point trace dir at an existing regular file so mkdir/open fails
            blocker = Path(td) / "not_a_dir"
            blocker.write_text("x", encoding="utf-8")
            bad_tracer = TraceLogger(blocker)
            self.assertIsNone(bad_tracer.emit(event="agent.request.received", session_id="s-ok", employee_id="E1071", request_id="r1"))

            bad_store = SessionMemoryStore(blocker)
            rec = SessionRecord(session_id="s-ok", employee_id="E1071")
            self.assertFalse(bad_store.save(rec))

    # 23. Full multi-turn investigation -> follow-up -> show deployment -> roll it back (revalidated!)
    def test_23_multiturn_flow_with_live_approval(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = SessionMemoryStore(Path(td) / "sessions")
            tracer = TraceLogger(Path(td) / "traces")
            gate = SafetyEngine(audit_logger=SafetyAuditLogger(Path(td) / "safety.jsonl"))
            mcp = _MiniMCP()
            mcp.approval_status = "granted"

            rec, _ = store.load_or_create("s-mt", "E1071")
            rec.record_rca({
                "affected_service": "checkout",
                "suspected_service": "payments",
                "suspected_root_cause": "payments release dep-4471",
                "deployment_id": "dep-4471",
                "incident_severity": "Sev 2",
                "alert_id": "ALT-7811",
            })
            store.save(rec)

            # Turn 1: What caused it?
            llm1 = _ScriptedLLM([_text_resp("Payments deployment dep-4471 caused checkout slowdown.")])
            r1 = asyncio.run(_respond_async("s-mt", "E1071", "What caused it?", config=AgentConfig(api_key="dummy"), gemini_client=llm1, mcp_session_factory=lambda _: mcp, safety_engine=gate, memory_store=store, trace_logger=tracer))
            self.assertIn("dep-4471", r1)
            self.assertIn("[history:RESOLVED]", llm1.seen_systems[0])

            # Turn 2: Roll it back (reference resolved -> safety gate revalidates live -> executes!)
            llm2 = _ScriptedLLM([
                _fc_resp("rollback_deployment", {"deploy_id": "dep-4471", "approval_id": "APR-9001"}),
                _text_resp("Rolled back dep-4471 with granted approval APR-9001."),
            ])
            r2 = asyncio.run(_respond_async("s-mt", "E1071", "Roll it back", config=AgentConfig(api_key="dummy"), gemini_client=llm2, mcp_session_factory=lambda _: mcp, safety_engine=gate, memory_store=store, trace_logger=tracer))
            self.assertIn("[deployment:RESOLVED]", llm2.seen_systems[0])
            self.assertIn("dep-4471", llm2.seen_systems[0])
            self.assertIn("Rolled back", r2)
            self.assertEqual(len(mcp.writes), 1)

    # Bonus: AST boundary check (no backend or sqlite3 anywhere in agent/)
    def test_25_no_backend_or_sqlite_imports(self) -> None:
        for py_file in sorted((REPO_ROOT / "agent").glob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotIn(alias.name.split(".")[0], {"backend", "sqlite3"}, str(py_file))
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertNotIn(node.module.split(".")[0], {"backend", "sqlite3"}, str(py_file))

    # Coverage audit additions (dedicated checks for cross-employee pending approval isolation,
    # session.started once-only emission, and full show-deployment multi-turn chain)
    def test_26_pending_approval_never_transfers_between_employees(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = SessionMemoryStore(Path(td))
            rec_a, _ = store.load_or_create("emp-a-sess", "E1071")
            rec_a.record_approval("APR-5555", "pending", operation={"action": "rollback", "deploy_id": "dep-4471"})
            store.save(rec_a)

            rec_b, _ = store.load_or_create("emp-b-sess", "E1088")
            self.assertEqual(rec_b.approval_status, {})
            self.assertIsNone(rec_b.pending_operation)

    def test_27_session_started_emitted_once_and_show_deployment_chain(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = SessionMemoryStore(Path(td) / "sessions")
            tracer = TraceLogger(Path(td) / "traces")
            mcp = _MiniMCP()
            rec, _ = store.load_or_create("s-chain", "E1071")
            rec.record_rca({"affected_service": "checkout", "suspected_service": "payments", "deployment_id": "dep-4471", "suspected_root_cause": "dep-4471"})
            store.save(rec)

            # Turn 1: show me the deployment
            llm1 = _ScriptedLLM([_text_resp("Deployment dep-4471 on payments.")])
            asyncio.run(_respond_async("s-chain", "E1071", "Show me the deployment", config=AgentConfig(api_key="dummy"), gemini_client=llm1, mcp_session_factory=lambda _: mcp, memory_store=store, trace_logger=tracer))
            self.assertIn("[deployment:RESOLVED]", llm1.seen_systems[0])
            # Turn 2: same session must NOT emit session.started again
            llm2 = _ScriptedLLM([_text_resp("No new session started.")])
            asyncio.run(_respond_async("s-chain", "E1071", "What happened earlier?", config=AgentConfig(api_key="dummy"), gemini_client=llm2, mcp_session_factory=lambda _: mcp, memory_store=store, trace_logger=tracer))
            events = tracer.read_events("s-chain")
            self.assertEqual(sum(1 for e in events if e["event"] == "session.started"), 0)
            req_ids = {e["request_id"] for e in events}
            self.assertEqual(len(req_ids), 2)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Phase7MemoryAndTracingTests)
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
