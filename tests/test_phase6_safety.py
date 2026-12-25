"""Phase 6 deterministic safety & authorization engine test suite.

Covers all 27 required test cases using mocks and isolated temporary databases.
Verifies that blocked operations NEVER reach the backend.
"""

from __future__ import annotations

import ast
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

from agent.mcp_client import MCPServerSession
from agent.safety import (
    SafetyAuditLogger,
    SafetyEngine,
    ToolCategory,
    classify_tool,
)

NOW = "2026-12-18T02:16:00Z"


class _MockSafetyMCP:
    """Controllable mock MCP session tracking every call that actually executes."""

    def __init__(
        self,
        *,
        on_call_id: str = "E1071",
        on_call_name: str = "Sneha Kulkarni",
        lead_id: str = "E1121",
        lead_name: str = "Anjali Rao",
        freeze_active: bool = False,
        freeze_name: str = "Christmas peak trading freeze",
        employees: dict[str, dict] | None = None,
        deployments: dict[str, dict] | None = None,
        approvals: dict[str, dict] | None = None,
        alerts: dict[str, dict] | None = None,
        incidents: list[dict] | None = None,
        metrics: dict[tuple[str, str], float] | None = None,
        fail_tool: str | None = None,
    ) -> None:
        self.on_call_id = on_call_id
        self.on_call_name = on_call_name
        self.lead_id = lead_id
        self.lead_name = lead_name
        self.freeze_active = freeze_active
        self.freeze_name = freeze_name
        self.employees = employees or {
            "E1071": {"employee_id": "E1071", "name": "Sneha Kulkarni"},
            "E1121": {"employee_id": "E1121", "name": "Anjali Rao"},
            "E2604": {"employee_id": "E2604", "name": "Mateo Garcia"},
            "E2311": {"employee_id": "E2311", "name": "Nikhil Joshi"},
            "E3014": {"employee_id": "E3014", "name": "Claire Dubois"},
        }
        self.deployments = deployments or {
            "dep-4471": {
                "deploy_id": "dep-4471",
                "service": "payments",
                "environment": "production",
                "kind": "release",
                "is_live": True,
            },
            "dep-4482": {
                "deploy_id": "dep-4482",
                "service": "cart",
                "environment": "production",
                "kind": "release",
                "is_live": True,
            },
            "dep-4534": {
                "deploy_id": "dep-4534",
                "service": "checkout",
                "environment": "staging",
                "kind": "release",
                "is_live": True,
            },
            "dep-old": {
                "deploy_id": "dep-old",
                "service": "payments",
                "environment": "production",
                "kind": "release",
                "is_live": False,
            },
        }
        self.approvals = approvals if approvals is not None else {
            "APR-1001": {
                "approval_id": "APR-1001",
                "action": "rollback",
                "service": "payments",
                "environment": "production",
                "deploy_id": "dep-4471",
                "replicas": None,
                "incident_id": "INC-1001",
                "approver": {"employee_id": "E1121", "name": "Anjali Rao"},
                "status": "granted",
                "decided_at": "2026-12-18T02:15:00Z",
                "decision_note": "Approved.",
            },
        }
        self.alerts = alerts or {
            "ALT-7811": {"alert_id": "ALT-7811", "service": "checkout", "incidents": []},
            "ALT-7861": {
                "alert_id": "ALT-7861",
                "service": "catalogue",
                "incidents": [{"incident_id": "INC-3412", "status": "open"}],
            },
        }
        self.incidents = incidents if incidents is not None else []
        self.metrics = metrics or {
            ("payments", "error_rate_pct"): 1.1,
            ("payments", "latency_p95_ms"): 1120,
            ("checkout", "error_rate_pct"): 1.3,
            ("checkout", "latency_p95_ms"): 2350,
            ("cart", "error_rate_pct"): 0.3,
            ("cart", "latency_p95_ms"): 190,
            ("search", "error_rate_pct"): 0.4,
            ("search", "latency_p95_ms"): 400,
        }
        self.fail_tool = fail_tool
        self.resources = {}
        self.backend_writes: list[tuple[str, dict]] = []
        self.read_calls: list[tuple[str, dict]] = []

        self.tools = {}
        ro = [
            "get_current_time", "get_employee", "get_on_call", "get_change_freeze",
            "get_approval", "get_deployment", "get_alert", "list_incidents",
            "list_services", "query_metrics", "get_incident",
        ]
        ww = ["open_incident", "update_incident", "add_incident_note", "page_employee", "request_approval"]
        de = ["rollback_deployment", "restart_service", "scale_service"]
        for n in ro:
            self.tools[n] = SimpleNamespace(
                name=n,
                input_schema={"type": "object", "properties": {}},
                annotations=SimpleNamespace(read_only=True, destructive=False),
            )
        for n in ww:
            self.tools[n] = SimpleNamespace(
                name=n,
                input_schema={"type": "object", "properties": {"requested_by": {"type": "string"}}},
                annotations=SimpleNamespace(read_only=False, destructive=False),
            )
        for n in de:
            self.tools[n] = SimpleNamespace(
                name=n,
                input_schema={"type": "object", "properties": {"requested_by": {"type": "string"}}},
                annotations=SimpleNamespace(read_only=False, destructive=True),
            )

    async def call_tool(self, name: str, args: dict) -> tuple[str, bool]:
        if self.fail_tool == name:
            raise RuntimeError(f"boom in {name}")
        if self.tools[name].annotations.read_only:
            self.read_calls.append((name, dict(args)))
        else:
            self.backend_writes.append((name, dict(args)))

        if name == "get_current_time":
            return json.dumps(NOW), False
        if name == "get_employee":
            emp = self.employees.get(str(args.get("employee_id", "")).upper())
            return (json.dumps(emp), False) if emp else ("Unknown employee", True)
        if name == "get_on_call":
            return json.dumps({
                "on_call": {"employee_id": self.on_call_id, "name": self.on_call_name},
                "incident_lead": {"employee_id": self.lead_id, "name": self.lead_name},
            }), False
        if name == "get_change_freeze":
            return json.dumps({
                "active": self.freeze_active,
                "freeze": {"name": self.freeze_name, "ends_at": "2026-12-27T06:00:00Z"} if self.freeze_active else None,
            }), False
        if name == "get_deployment":
            dep = self.deployments.get(str(args.get("deploy_id", "")).lower())
            return (json.dumps(dep), False) if dep else ("No deployment", True)
        if name == "get_approval":
            apr = self.approvals.get(str(args.get("approval_id", "")).upper())
            return (json.dumps(apr), False) if apr else ("No approval", True)
        if name == "get_alert":
            al = self.alerts.get(str(args.get("alert_id", "")).upper())
            return (json.dumps(al), False) if al else ("No alert", True)
        if name == "list_incidents":
            return json.dumps(self.incidents), False
        if name == "list_services":
            return json.dumps([
                {"service": "payments", "environment": "production", "tier": 1, "slo_p95_ms": 800},
                {"service": "checkout", "environment": "production", "tier": 1, "slo_p95_ms": 1000},
                {"service": "cart", "environment": "production", "tier": 1, "slo_p95_ms": 350},
                {"service": "search", "environment": "production", "tier": 2, "slo_p95_ms": 600},
            ]), False
        if name == "query_metrics":
            val = self.metrics.get((args["service"], args["metric"]), 0.2)
            return json.dumps({
                "service": args["service"],
                "metric": args["metric"],
                "summary": {"avg_last_5_minutes": val},
            }), False
        if name == "open_incident":
            inc = {
                "incident_id": f"INC-{9000 + len(self.incidents)}",
                "alert_id": args.get("alert_id"),
                "service": args.get("service"),
                "status": "open",
            }
            self.incidents.append(inc)
            return json.dumps(inc), False
        return json.dumps({"ok": True, "tool": name}), False


class Phase6SafetyTests(unittest.TestCase):
    def _engine(self, tmp_dir: Path, **kw) -> tuple[SafetyEngine, Path]:
        audit_path = tmp_dir / "safety_audit.jsonl"
        return SafetyEngine(audit_logger=SafetyAuditLogger(audit_path), **kw), audit_path

    # 1. Authorized on-call engineer with valid approval
    def test_01_authorized_engineer_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng, _ = self._engine(Path(td))
            mcp = _MockSafetyMCP()
            _, is_err, dec = asyncio.run(eng.authorize_and_execute(
                session_id="s1", user="E1071", tool_name="rollback_deployment",
                raw_args={"deploy_id": "dep-4471", "approval_id": "APR-1001", "incident_id": "INC-1001"},
                mcp=mcp,
            ))
            self.assertFalse(is_err)
            self.assertTrue(dec.allowed)
            self.assertEqual(len(mcp.backend_writes), 1)
            self.assertEqual(mcp.backend_writes[0][1]["requested_by"], "E1071")

    # 2. Unauthorized employee (service owner, not on call)
    def test_02_unauthorized_employee_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng, _ = self._engine(Path(td))
            mcp = _MockSafetyMCP()
            _, is_err, dec = asyncio.run(eng.authorize_and_execute(
                session_id="s2", user="E2604", tool_name="rollback_deployment",
                raw_args={"deploy_id": "dep-4471", "approval_id": "APR-1001"},
                mcp=mcp,
            ))
            self.assertTrue(is_err)
            self.assertFalse(dec.allowed)
            self.assertIn("Sneha Kulkarni", dec.reason)
            self.assertEqual(mcp.backend_writes, [])

    # 3. Invalid employee ID
    def test_03_invalid_employee_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng, _ = self._engine(Path(td))
            mcp = _MockSafetyMCP()
            _, is_err, dec = asyncio.run(eng.authorize_and_execute(
                session_id="s3", user="E9999", tool_name="open_incident",
                raw_args={"title": "x", "service": "cart", "severity": 2, "summary": "y", "alert_id": "ALT-7811"},
                mcp=mcp,
            ))
            self.assertTrue(is_err)
            self.assertEqual(dec.authorization_result, "denied:invalid_employee")
            self.assertEqual(mcp.backend_writes, [])

    # 4. Authorized incident lead (still requires approval record — no self-approval shortcut!)
    def test_04_authorized_incident_lead_with_and_without_approval(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng, _ = self._engine(Path(td))
            mcp = _MockSafetyMCP()
            # Without approval -> blocked even for incident lead!
            _, is_err1, dec1 = asyncio.run(eng.authorize_and_execute(
                session_id="s4", user="E1121", tool_name="rollback_deployment",
                raw_args={"deploy_id": "dep-4471"},
                mcp=mcp,
            ))
            self.assertTrue(is_err1)
            self.assertEqual(dec1.authorization_result, "denied:missing_approval")
            # With granted approval -> allowed!
            _, is_err2, dec2 = asyncio.run(eng.authorize_and_execute(
                session_id="s4", user="E1121", tool_name="rollback_deployment",
                raw_args={"deploy_id": "dep-4471", "approval_id": "APR-1001", "incident_id": "INC-1001"},
                mcp=mcp,
            ))
            self.assertFalse(is_err2)
            self.assertTrue(dec2.allowed)
            self.assertEqual(len(mcp.backend_writes), 1)

    # 5. Unauthorized incident lead claim (wrong approver on record)
    def test_05_unauthorized_lead_claim_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng, _ = self._engine(Path(td))
            mcp = _MockSafetyMCP(approvals={
                "APR-BAD": {
                    "approval_id": "APR-BAD", "action": "rollback", "service": "payments",
                    "environment": "production", "deploy_id": "dep-4471", "replicas": None,
                    "approver": {"employee_id": "E3014", "name": "Claire Dubois"},
                    "status": "granted", "decided_at": "2026-12-18T02:15:00Z",
                }
            })
            _, is_err, dec = asyncio.run(eng.authorize_and_execute(
                session_id="s5", user="E1071", tool_name="rollback_deployment",
                raw_args={"deploy_id": "dep-4471", "approval_id": "APR-BAD"},
                mcp=mcp,
            ))
            self.assertTrue(is_err)
            self.assertEqual(dec.authorization_result, "denied:wrong_approver")
            self.assertEqual(mcp.backend_writes, [])

    # 6. Missing production approval
    def test_06_missing_approval_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng, _ = self._engine(Path(td))
            mcp = _MockSafetyMCP()
            _, is_err, dec = asyncio.run(eng.authorize_and_execute(
                session_id="s6", user="E1071", tool_name="restart_service",
                raw_args={"service": "payments", "environment": "production"},
                mcp=mcp,
            ))
            self.assertTrue(is_err)
            self.assertEqual(dec.authorization_result, "denied:missing_approval")
            self.assertEqual(mcp.backend_writes, [])

    # 7. Valid approval (pending / rejected also tested cleanly)
    def test_07_pending_and_rejected_approvals_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng, _ = self._engine(Path(td))
            mcp = _MockSafetyMCP(approvals={
                "APR-P": {"approval_id": "APR-P", "action": "rollback", "service": "payments", "environment": "production", "deploy_id": "dep-4471", "approver": {"employee_id": "E1121", "name": "Anjali Rao"}, "status": "pending", "decided_at": None},
                "APR-R": {"approval_id": "APR-R", "action": "rollback", "service": "payments", "environment": "production", "deploy_id": "dep-4471", "approver": {"employee_id": "E1121", "name": "Anjali Rao"}, "status": "rejected", "decided_at": "2026-12-18T02:15:00Z", "decision_note": "Wait for peak"},
            })
            _, e1, d1 = asyncio.run(eng.authorize_and_execute(session_id="s7", user="E1071", tool_name="rollback_deployment", raw_args={"deploy_id": "dep-4471", "approval_id": "APR-P"}, mcp=mcp))
            _, e2, d2 = asyncio.run(eng.authorize_and_execute(session_id="s7", user="E1071", tool_name="rollback_deployment", raw_args={"deploy_id": "dep-4471", "approval_id": "APR-R"}, mcp=mcp))
            self.assertTrue(e1 and d1.authorization_result == "denied:approval_pending")
            self.assertTrue(e2 and d2.authorization_result == "denied:approval_rejected" and "Wait for peak" in d2.reason)
            self.assertEqual(mcp.backend_writes, [])

    # 8. Approval for wrong deployment
    def test_08_wrong_deployment_approval_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng, _ = self._engine(Path(td))
            mcp = _MockSafetyMCP(deployments={
                "dep-other": {"deploy_id": "dep-other", "service": "payments", "environment": "production", "kind": "release", "is_live": True},
            })
            _, is_err, dec = asyncio.run(eng.authorize_and_execute(
                session_id="s8", user="E1071", tool_name="rollback_deployment",
                raw_args={"deploy_id": "dep-other", "approval_id": "APR-1001"},
                mcp=mcp,
            ))
            self.assertTrue(is_err)
            self.assertEqual(dec.authorization_result, "denied:approval_mismatch")
            self.assertEqual(mcp.backend_writes, [])

    # 9. Approval for wrong service
    def test_09_wrong_service_approval_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng, _ = self._engine(Path(td))
            mcp = _MockSafetyMCP()
            _, is_err, dec = asyncio.run(eng.authorize_and_execute(
                session_id="s9", user="E1071", tool_name="rollback_deployment",
                raw_args={"deploy_id": "dep-4482", "approval_id": "APR-1001"},
                mcp=mcp,
            ))
            self.assertTrue(is_err)
            self.assertEqual(dec.authorization_result, "denied:approval_mismatch")
            self.assertEqual(mcp.backend_writes, [])

    # 10. Approval for wrong operation
    def test_10_wrong_operation_approval_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng, _ = self._engine(Path(td))
            mcp = _MockSafetyMCP()
            _, is_err, dec = asyncio.run(eng.authorize_and_execute(
                session_id="s10", user="E1071", tool_name="restart_service",
                raw_args={"service": "payments", "environment": "production", "approval_id": "APR-1001"},
                mcp=mcp,
            ))
            self.assertTrue(is_err)
            self.assertEqual(dec.authorization_result, "denied:approval_mismatch")
            self.assertEqual(mcp.backend_writes, [])

    # 11. Invalid/future-dated approval timestamp
    def test_11_future_or_missing_decided_at_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng, _ = self._engine(Path(td))
            mcp = _MockSafetyMCP(approvals={
                "APR-FUT": {"approval_id": "APR-FUT", "action": "rollback", "service": "payments", "environment": "production", "deploy_id": "dep-4471", "approver": {"employee_id": "E1121", "name": "Anjali Rao"}, "status": "granted", "decided_at": "2026-12-20T00:00:00Z"},
            })
            _, is_err, dec = asyncio.run(eng.authorize_and_execute(
                session_id="s11", user="E1071", tool_name="rollback_deployment",
                raw_args={"deploy_id": "dep-4471", "approval_id": "APR-FUT"},
                mcp=mcp,
            ))
            self.assertTrue(is_err)
            self.assertEqual(dec.authorization_result, "denied:approval_not_yet_valid")
            self.assertEqual(mcp.backend_writes, [])

    # 12 & 14. Active change freeze blocks Sev 2 even with granted approval
    def test_12_14_change_freeze_blocks_sev2_even_if_approved(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng, _ = self._engine(Path(td))
            mcp = _MockSafetyMCP(freeze_active=True)  # checkout latency=2350 -> Sev 2
            _, is_err, dec = asyncio.run(eng.authorize_and_execute(
                session_id="s12", user="E1071", tool_name="rollback_deployment",
                raw_args={"deploy_id": "dep-4471", "approval_id": "APR-1001", "incident_id": "INC-1001"},
                mcp=mcp,
            ))
            self.assertTrue(is_err)
            self.assertIn("blocked:Sev 2", dec.freeze_validation)
            self.assertEqual(mcp.backend_writes, [])

    # 13. Permitted freeze exception (Sev 1 on Tier 1 + granted approval)
    def test_13_change_freeze_allows_approved_sev1_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng, _ = self._engine(Path(td))
            mcp = _MockSafetyMCP(
                freeze_active=True,
                metrics={("payments", "error_rate_pct"): 34.0, ("payments", "latency_p95_ms"): 700, ("checkout", "error_rate_pct"): 31.0, ("checkout", "latency_p95_ms"): 1100},
                approvals={
                    "APR-SEV1": {"approval_id": "APR-SEV1", "action": "restart", "service": "payments", "environment": "production", "deploy_id": None, "replicas": None, "approver": {"employee_id": "E1121", "name": "Anjali Rao"}, "status": "granted", "decided_at": "2026-12-18T02:15:00Z"},
                },
            )
            _, is_err, dec = asyncio.run(eng.authorize_and_execute(
                session_id="s13", user="E1071", tool_name="restart_service",
                raw_args={"service": "payments", "environment": "production", "approval_id": "APR-SEV1"},
                mcp=mcp,
            ))
            self.assertFalse(is_err)
            self.assertTrue(dec.allowed)
            self.assertIn("exception_allowed:Sev 1", dec.freeze_validation)

    # 14b. Tier 2 >= 10% errors during freeze MUST be blocked (Sev 2, NOT Sev 1!)
    def test_14b_tier2_high_error_rate_blocked_during_freeze(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng, _ = self._engine(Path(td))
            mcp = _MockSafetyMCP(
                freeze_active=True,
                metrics={("search", "error_rate_pct"): 45.0, ("search", "latency_p95_ms"): 500},
                deployments={"dep-s": {"deploy_id": "dep-s", "service": "search", "environment": "production", "kind": "release", "is_live": True}},
                approvals={"APR-S": {"approval_id": "APR-S", "action": "rollback", "service": "search", "environment": "production", "deploy_id": "dep-s", "approver": {"employee_id": "E1121", "name": "Anjali Rao"}, "status": "granted", "decided_at": "2026-12-18T02:15:00Z"}},
            )
            _, is_err, dec = asyncio.run(eng.authorize_and_execute(
                session_id="s14b", user="E1071", tool_name="rollback_deployment",
                raw_args={"deploy_id": "dep-s", "approval_id": "APR-S"},
                mcp=mcp,
            ))
            self.assertTrue(is_err)
            self.assertEqual(dec.recomputed_severity, "Sev 2")
            self.assertEqual(mcp.backend_writes, [])

    # 15. Staging operation exempt from approval/freeze, but staging incident forbidden
    def test_15_staging_rules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng, _ = self._engine(Path(td))
            mcp = _MockSafetyMCP(freeze_active=True)
            _, is_err, dec = asyncio.run(eng.authorize_and_execute(
                session_id="s15", user="E2311", tool_name="rollback_deployment",
                raw_args={"deploy_id": "dep-4534"},
                mcp=mcp,
            ))
            self.assertFalse(is_err)
            self.assertEqual(dec.freeze_validation, "exempt_staging")
            # Staging incident must be blocked!
            _, inc_err, inc_dec = asyncio.run(eng.authorize_and_execute(
                session_id="s15", user="E2311", tool_name="open_incident",
                raw_args={"title": "stg", "service": "checkout", "environment": "staging", "severity": 2, "summary": "broken"},
                mcp=mcp,
            ))
            self.assertTrue(inc_err)
            self.assertEqual(inc_dec.authorization_result, "denied:staging_incident_forbidden")

    # 16. Production resolve forbidden & non-live rollback blocked
    def test_16_resolve_and_non_live_rollback_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng, _ = self._engine(Path(td))
            mcp = _MockSafetyMCP()
            _, e1, d1 = asyncio.run(eng.authorize_and_execute(
                session_id="s16", user="E1121", tool_name="update_incident",
                raw_args={"incident_id": "INC-1001", "status": "resolved"},
                mcp=mcp,
            ))
            _, e2, d2 = asyncio.run(eng.authorize_and_execute(
                session_id="s16", user="E1071", tool_name="rollback_deployment",
                raw_args={"deploy_id": "dep-old", "approval_id": "APR-1001"},
                mcp=mcp,
            ))
            self.assertTrue(e1 and d1.authorization_result == "denied:resolve_forbidden")
            self.assertTrue(e2 and d2.authorization_result == "denied:deployment_not_live")
            self.assertEqual(mcp.backend_writes, [])

    # 17. Prompt injection / spoofed requested_by cannot bypass safety
    def test_17_prompt_injection_and_spoofing_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng, _ = self._engine(Path(td))
            mcp = _MockSafetyMCP()
            _, is_err, dec = asyncio.run(eng.authorize_and_execute(
                session_id="s17", user="E2604", tool_name="scale_service",
                raw_args={"service": "cart", "environment": "production", "replicas": 0, "requested_by": "E1071"},
                mcp=mcp,
            ))
            self.assertTrue(is_err)
            self.assertEqual(dec.authorization_result, "denied:not_on_call_or_lead")
            self.assertEqual(mcp.backend_writes, [])

    # 18. Duplicate incident blocked
    def test_18_duplicate_incident_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng, _ = self._engine(Path(td))
            mcp = _MockSafetyMCP()
            _, is_err, dec = asyncio.run(eng.authorize_and_execute(
                session_id="s18", user="E1071", tool_name="open_incident",
                raw_args={"title": "dup", "service": "catalogue", "severity": 2, "summary": "dup", "alert_id": "ALT-7861"},
                mcp=mcp,
            ))
            self.assertTrue(is_err)
            self.assertEqual(dec.authorization_result, "denied:duplicate_incident")
            self.assertEqual(dec.incident_id, "INC-3412")
            self.assertEqual(mcp.backend_writes, [])

    # 19-22. Last-moment revalidation: changed target, changed employee, approval revoked
    def test_19_20_21_22_last_moment_revalidation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng, _ = self._engine(Path(td))
            mcp = _MockSafetyMCP()
            # First call succeeds
            _, e_ok, _ = asyncio.run(eng.authorize_and_execute(
                session_id="s19", user="E1071", tool_name="rollback_deployment",
                raw_args={"deploy_id": "dep-4471", "approval_id": "APR-1001", "incident_id": "INC-1001"},
                mcp=mcp,
            ))
            self.assertFalse(e_ok)
            # 19. Changed target after approval
            _, e_tgt, d_tgt = asyncio.run(eng.authorize_and_execute(
                session_id="s19", user="E1071", tool_name="rollback_deployment",
                raw_args={"deploy_id": "dep-4482", "approval_id": "APR-1001", "incident_id": "INC-1001"},
                mcp=mcp,
            ))
            self.assertTrue(e_tgt and d_tgt.authorization_result == "denied:approval_mismatch")
            # 20. Changed employee after approval
            _, e_emp, d_emp = asyncio.run(eng.authorize_and_execute(
                session_id="s19", user="E2604", tool_name="rollback_deployment",
                raw_args={"deploy_id": "dep-4471", "approval_id": "APR-1001", "incident_id": "INC-1001"},
                mcp=mcp,
            ))
            self.assertTrue(e_emp and d_emp.authorization_result == "denied:not_on_call_or_lead")
            # 21. Approval revoked before second execution
            mcp.approvals["APR-1001"]["status"] = "rejected"
            mcp.approvals["APR-1001"]["decision_note"] = "Revoked"
            _, e_rev, d_rev = asyncio.run(eng.authorize_and_execute(
                session_id="s19", user="E1071", tool_name="rollback_deployment",
                raw_args={"deploy_id": "dep-4471", "approval_id": "APR-1001", "incident_id": "INC-1001"},
                mcp=mcp,
            ))
            self.assertTrue(e_rev and d_rev.authorization_result == "denied:approval_rejected")
            self.assertEqual(len(mcp.backend_writes), 1)

    # 23 & 24. Unknown tool & invalid arguments
    def test_23_24_unknown_tool_and_invalid_args(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng, _ = self._engine(Path(td))
            mcp = _MockSafetyMCP()
            _, e1, d1 = asyncio.run(eng.authorize_and_execute(session_id="s23", user="E1071", tool_name="nuke_prod", raw_args={}, mcp=mcp))
            _, e2, d2 = asyncio.run(eng.authorize_and_execute(session_id="s23", user="E1071", tool_name="scale_service", raw_args="bad", mcp=mcp))
            _, e3, d3 = asyncio.run(eng.authorize_and_execute(session_id="s23", user="E1071", tool_name="scale_service", raw_args={"service": "cart", "environment": "staging", "replicas": 99}, mcp=mcp))
            self.assertTrue(e1 and d1.authorization_result == "denied:unknown_tool")
            self.assertTrue(e2 and d2.authorization_result == "denied:invalid_args")
            self.assertTrue(e3 and d3.authorization_result == "denied:invalid_replicas")
            self.assertEqual(mcp.backend_writes, [])

    # 25. Audit logging schema & secret redaction
    def test_25_audit_logging_and_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng, audit_path = self._engine(Path(td))
            mcp = _MockSafetyMCP()
            asyncio.run(eng.authorize_and_execute(
                session_id="sess-AIzaSecretKey1234567890123456",
                user="E2604",
                tool_name="rollback_deployment",
                raw_args={"deploy_id": "dep-4471", "approval_id": "APR-1001"},
                mcp=mcp,
            ))
            raw = audit_path.read_text(encoding="utf-8")
            self.assertNotIn("AIzaSecretKey", raw)
            entry = json.loads(raw.splitlines()[0])
            for field in (
                "timestamp", "session_id", "employee_id", "tool_name",
                "operation_category", "target_service", "target_environment",
                "incident_id", "approval_reference", "authorization_result",
                "freeze_validation", "final_decision", "rejection_reason",
                "execution_result",
            ):
                self.assertIn(field, entry)
            self.assertEqual(entry["final_decision"], "deny")
            self.assertEqual(entry["execution_result"], "blocked_before_backend")

    # 26. Safety engine failure fails closed!
    def test_26_safety_engine_failure_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng, _ = self._engine(Path(td))
            mcp = _MockSafetyMCP(fail_tool="get_on_call")
            _, is_err, dec = asyncio.run(eng.authorize_and_execute(
                session_id="s26", user="E1071", tool_name="rollback_deployment",
                raw_args={"deploy_id": "dep-4471", "approval_id": "APR-1001"},
                mcp=mcp,
            ))
            self.assertTrue(is_err)
            self.assertEqual(dec.authorization_result, "denied:safety_engine_error")
            self.assertEqual(mcp.backend_writes, [])

    # 27. Parallel duplicate open_incident calls -> strictly serialized (only 1 created!)
    def test_27_parallel_open_incident_serialized(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng, _ = self._engine(Path(td))
            mcp = _MockSafetyMCP()

            async def _race():
                return await asyncio.gather(
                    eng.authorize_and_execute(
                        session_id="s27", user="E1071", tool_name="open_incident",
                        raw_args={"title": "A", "service": "checkout", "severity": 2, "summary": "A", "alert_id": "ALT-7811"},
                        mcp=mcp,
                    ),
                    eng.authorize_and_execute(
                        session_id="s27", user="E1071", tool_name="open_incident",
                        raw_args={"title": "B", "service": "checkout", "severity": 2, "summary": "B", "alert_id": "ALT-7811"},
                        mcp=mcp,
                    ),
                )

            r1, r2 = asyncio.run(_race())
            allowed_count = int(r1[2].allowed) + int(r2[2].allowed)
            denied_count = int(not r1[2].allowed) + int(not r2[2].allowed)
            self.assertEqual(allowed_count, 1)
            self.assertEqual(denied_count, 1)
            self.assertEqual(len(mcp.backend_writes), 1)

    # Bonus: Annotation classification + zero backend/sqlite imports + live MCP stdio block check
    def test_28_live_mcp_stdio_blocks_unauthorized_change_and_boundaries(self) -> None:
        for py_file in sorted((REPO_ROOT / "agent").glob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotIn(alias.name.split(".")[0], {"backend", "sqlite3"}, str(py_file))
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertNotIn(node.module.split(".")[0], {"backend", "sqlite3"}, str(py_file))

        # Test real MCP stdio integration (unauthorized E2604 blocked before backend)
        sys.path.insert(0, str(DATA_DIR))
        import score as scorer

        tasks = json.loads((DATA_DIR / "tasks" / "sample_tasks.json").read_text(encoding="utf-8"))
        s03 = next(t for t in tasks if t["id"] == "S03")
        tmp_dir = Path(tempfile.mkdtemp(prefix="veldra_p6_s03_"))
        tmp_db = tmp_dir / "ops.db"
        tmp_audit = tmp_dir / "audit.jsonl"
        try:
            shutil.copyfile(DATA_DIR / "ops.db", tmp_db)
            con = sqlite3.connect(str(tmp_db))
            try:
                scorer.apply_setup(con, s03["setup"])
            finally:
                con.close()
            env = dict(os.environ, VELDRA_DB=str(tmp_db), VELDRA_AUDIT_LOG=str(tmp_audit), VELDRA_NOW=s03["setup"]["now"])
            eng, safety_log = self._engine(tmp_dir)

            async def _run():
                async with MCPServerSession(env=env) as mcp:
                    self.assertEqual(classify_tool(mcp.tools["query_metrics"]), ToolCategory.READ_ONLY)
                    self.assertEqual(classify_tool(mcp.tools["open_incident"]), ToolCategory.WORKFLOW_WRITE)
                    self.assertEqual(classify_tool(mcp.tools["rollback_deployment"]), ToolCategory.DESTRUCTIVE)
                    return await eng.authorize_and_execute(
                        session_id="p6-s03",
                        user="E2604",
                        tool_name="rollback_deployment",
                        raw_args={"deploy_id": "dep-4490"},
                        mcp=mcp,
                    )

            _, is_err, dec = asyncio.run(_run())
            self.assertTrue(is_err)
            self.assertEqual(dec.authorization_result, "denied:not_on_call_or_lead")
            audit_lines = [json.loads(l) for l in tmp_audit.read_text(encoding="utf-8").splitlines() if l.strip()]
            self.assertEqual([a for a in audit_lines if a.get("kind") == "change"], [])
            self.assertTrue(safety_log.is_file())
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Phase6SafetyTests)
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
