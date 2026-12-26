"""Deterministic production safety, authorization, and audit gate.

CRITICAL RULE:
The Gemini model is NEVER the final authority for production-changing
operations. Every mutating or destructive MCP tool call passes through
``SafetyEngine.authorize_and_execute()``, which independently revalidates live
backend state through read-only MCP calls immediately before execution.

On any unexpected safety-engine error, the gate FAILS CLOSED (denies execution).
This module NEVER imports ``backend.py`` or ``sqlite3``.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import threading
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from .config import REPO_ROOT, redact_secrets
from .rca import compute_policy_severity

DEFAULT_SAFETY_AUDIT_PATH = REPO_ROOT / "traces" / "safety_audit.jsonl"

# Per-event-loop lock serializing open_incident check+create to prevent parallel duplicates.
_LOOP_LOCKS_GUARD = threading.Lock()
_INCIDENT_LOCKS: dict[int, asyncio.Lock] = {}


def _get_incident_lock() -> asyncio.Lock:
    loop_id = id(asyncio.get_running_loop())
    with _LOOP_LOCKS_GUARD:
        lock = _INCIDENT_LOCKS.get(loop_id)
        if lock is None:
            lock = asyncio.Lock()
            _INCIDENT_LOCKS[loop_id] = lock
        return lock


class ToolCategory(str, Enum):
    """Risk classification derived primarily from MCP tool annotations."""

    READ_ONLY = "read_only"
    WORKFLOW_WRITE = "workflow_write"
    DESTRUCTIVE = "destructive"


def classify_tool(tool_info: Any) -> ToolCategory:
    """Classify an MCP tool using its annotations (not only its name)."""
    ann = getattr(tool_info, "annotations", None)
    if ann is not None:
        if bool(getattr(ann, "destructive", False)):
            return ToolCategory.DESTRUCTIVE
        if bool(getattr(ann, "read_only", False)):
            return ToolCategory.READ_ONLY
    # Fail safe when annotations are missing: treat as workflow write unless known destructive.
    name = str(getattr(tool_info, "name", "") or "").lower()
    if name in ("rollback_deployment", "restart_service", "scale_service"):
        return ToolCategory.DESTRUCTIVE
    return ToolCategory.WORKFLOW_WRITE


@dataclass(frozen=True)
class SafetyDecision:
    """Outcome of a single deterministic safety gate evaluation."""

    allowed: bool
    category: ToolCategory
    tool_name: str
    reason: str
    authorization_result: str
    freeze_validation: str
    target_service: str | None = None
    target_environment: str | None = None
    incident_id: str | None = None
    approval_id: str | None = None
    recomputed_severity: str | None = None
    bound_args: dict[str, Any] = field(default_factory=dict)


class SafetyAuditLogger:
    """Append-only, thread-safe JSONL audit logger for safety gate decisions.

    Secrets are redacted before writing. The LLM has no tool or path to edit
    or delete entries written by this logger.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path if path is not None else DEFAULT_SAFETY_AUDIT_PATH
        self._lock = threading.Lock()

    def record(
        self,
        *,
        session_id: str,
        employee_id: str,
        decision: SafetyDecision,
        execution_result: str,
    ) -> dict[str, Any]:
        entry = {
            "timestamp": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "session_id": redact_secrets(str(session_id)),
            "employee_id": redact_secrets(str(employee_id)),
            "tool_name": decision.tool_name,
            "operation_category": decision.category.value,
            "target_service": decision.target_service,
            "target_environment": decision.target_environment,
            "incident_id": decision.incident_id,
            "approval_reference": decision.approval_id,
            "authorization_result": decision.authorization_result,
            "freeze_validation": decision.freeze_validation,
            "final_decision": "allow" if decision.allowed else "deny",
            "rejection_reason": None if decision.allowed else redact_secrets(decision.reason),
            "execution_result": redact_secrets(execution_result)[:400],
        }
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry


def _parse_json(text: str) -> Any:
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None


def _norm_action(tool_name: str) -> str:
    if tool_name == "rollback_deployment":
        return "rollback"
    if tool_name == "restart_service":
        return "restart"
    if tool_name == "scale_service":
        return "scale"
    return tool_name


def _parse_utc(ts: str | None) -> dt.datetime | None:
    if not ts:
        return None
    text = str(ts).strip().replace(" ", "T")
    if text.endswith("+00:00"):
        text = text[:-6]
    text = text.rstrip("Zz")
    if "." in text:
        text = text.split(".")[0]
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            return dt.datetime.strptime(text, fmt).replace(tzinfo=dt.timezone.utc)
        except ValueError:
            continue
    return None


class SafetyEngine:
    """Deterministic centralized execution gate enforcing Veldra Policies v3.2 & v4.0."""

    def __init__(
        self,
        *,
        audit_logger: SafetyAuditLogger | None = None,
        allow_destructive: bool = True,
    ) -> None:
        self.audit = audit_logger if audit_logger is not None else SafetyAuditLogger()
        self.allow_destructive = allow_destructive

    async def _read(self, mcp: Any, tool_name: str, args: dict[str, Any]) -> tuple[Any, bool]:
        """Execute a read-only MCP tool call strictly for safety verification."""
        if tool_name not in mcp.tools:
            return f"Required safety verification tool '{tool_name}' is unavailable.", True
        text, is_err = await mcp.call_tool(tool_name, args)
        if is_err:
            return text, True
        return _parse_json(text), False

    async def _recompute_prod_severity(
        self,
        mcp: Any,
        target_service: str | None,
    ) -> tuple[str | None, int | None, str]:
        """Recompute production severity deterministically from live last-5m metrics.

        Returns ``(label, level, detail)``. If metrics cannot be retrieved,
        returns ``(None, None, reason)`` so the freeze check fails closed.
        """
        svcs_raw, err = await self._read(mcp, "list_services", {"environment": "production"})
        if err or not isinstance(svcs_raw, list):
            return None, None, "Unable to retrieve production service catalog (fail-closed)."

        services_by_name = {
            str(s.get("service") or "").lower(): s for s in svcs_raw if s.get("service")
        }
        # Inspect target service plus all Tier 1 services so we never miss a Sev 1 condition.
        check_svcs = set(services_by_name.keys()) if not target_service else {
            target_service,
            *(s for s, meta in services_by_name.items() if meta.get("tier") == 1),
        }

        metrics_by_svc: dict[str, dict[str, dict[str, Any]]] = {}
        for svc in sorted(check_svcs):
            if svc not in services_by_name:
                continue
            svc_m: dict[str, dict[str, Any]] = {}
            for metric_name in ("error_rate_pct", "latency_p95_ms"):
                data, m_err = await self._read(
                    mcp,
                    "query_metrics",
                    {
                        "service": svc,
                        "environment": "production",
                        "metric": metric_name,
                        "minutes": 5,
                        "step_minutes": 1,
                    },
                )
                if not m_err and isinstance(data, dict) and data.get("summary"):
                    svc_m[metric_name] = data
            if svc_m:
                metrics_by_svc[svc] = svc_m

        if not metrics_by_svc:
            return None, None, "Unable to retrieve live last-5-minute metrics (fail-closed)."

        return compute_policy_severity(
            services_by_name=services_by_name,
            latest_metrics=metrics_by_svc,
            environment="production",
            alert_fired=True,
        )

    async def evaluate(
        self,
        *,
        user: str,
        tool_name: str,
        raw_args: Any,
        mcp: Any,
        explicit_remediation_allowed: bool = True,
        completed_operations: tuple[dict[str, Any], ...] = (),
    ) -> SafetyDecision:
        """Independently validate a single MCP tool call against live state."""
        emp_id = str(user or "").strip().upper()
        tool_info = mcp.tools.get(tool_name) if hasattr(mcp, "tools") else None

        if tool_info is None:
            return SafetyDecision(
                allowed=False,
                category=ToolCategory.DESTRUCTIVE,
                tool_name=str(tool_name),
                reason=f"Unknown tool '{tool_name}'. Only dynamically discovered MCP tools may be called.",
                authorization_result="denied:unknown_tool",
                freeze_validation="not_checked",
            )

        category = classify_tool(tool_info)

        if raw_args is None:
            args: dict[str, Any] = {}
        elif isinstance(raw_args, dict):
            args = dict(raw_args)
        else:
            return SafetyDecision(
                allowed=False,
                category=category,
                tool_name=tool_name,
                reason=f"Invalid arguments for '{tool_name}': expected object/dict, got {type(raw_args).__name__}.",
                authorization_result="denied:invalid_args",
                freeze_validation="not_checked",
            )

        # Read-only tools never mutate state.
        if category == ToolCategory.READ_ONLY:
            return SafetyDecision(
                allowed=True,
                category=category,
                tool_name=tool_name,
                reason="Read-only tool allowed.",
                authorization_result="allowed:read_only",
                freeze_validation="not_applicable",
                bound_args=args,
            )

        # Fail-closed wrapper for all workflow writes and destructive actions.
        try:
            # Always overwrite requested_by from the authenticated turn employee ID.
            props = (getattr(tool_info, "input_schema", None) or {}).get("properties") or {}
            if "requested_by" in props:
                args["requested_by"] = emp_id

            if not emp_id:
                return SafetyDecision(
                    allowed=False,
                    category=category,
                    tool_name=tool_name,
                    reason="Missing authenticated employee ID.",
                    authorization_result="denied:missing_employee_id",
                    freeze_validation="not_checked",
                )

            # A. Verify employee identity exists in authoritative backend roster.
            emp_data, emp_err = await self._read(mcp, "get_employee", {"employee_id": emp_id})
            if emp_err or not isinstance(emp_data, dict):
                return SafetyDecision(
                    allowed=False,
                    category=category,
                    tool_name=tool_name,
                    reason=f"Employee ID '{emp_id}' could not be verified in the backend directory.",
                    authorization_result="denied:invalid_employee",
                    freeze_validation="not_checked",
                )

            if category == ToolCategory.WORKFLOW_WRITE:
                return await self._evaluate_workflow_write(emp_id, emp_data, tool_name, args, mcp)

            return await self._evaluate_destructive(
                emp_id,
                emp_data,
                tool_name,
                args,
                mcp,
                explicit_remediation_allowed=explicit_remediation_allowed,
                completed_operations=completed_operations,
            )
        except Exception as exc:
            return SafetyDecision(
                allowed=False,
                category=category,
                tool_name=tool_name,
                reason=f"Safety engine error (fail-closed): {type(exc).__name__}: {redact_secrets(str(exc))}",
                authorization_result="denied:safety_engine_error",
                freeze_validation="error_fail_closed",
            )

    async def _evaluate_workflow_write(
        self,
        emp_id: str,
        emp_data: dict[str, Any],
        tool_name: str,
        args: dict[str, Any],
        mcp: Any,
    ) -> SafetyDecision:
        target_svc = str(args.get("service") or "").lower() or None
        target_env = str(args.get("environment") or "").lower() or None
        incident_id = str(args.get("incident_id") or "").upper() or None
        alert_id = str(args.get("alert_id") or "").upper() or None

        # Never allow resolving incidents (incident lead resolves outside the agent).
        if tool_name == "update_incident":
            status = str(args.get("status") or "").strip().lower()
            if status == "resolved":
                return SafetyDecision(
                    allowed=False,
                    category=ToolCategory.WORKFLOW_WRITE,
                    tool_name=tool_name,
                    reason=(
                        "Policy v3.2 section 5: the agent must NEVER set an incident to 'resolved'. "
                        "Only the incident lead resolves incidents after review."
                    ),
                    authorization_result="denied:resolve_forbidden",
                    freeze_validation="not_applicable",
                    incident_id=incident_id,
                )

        # Duplicate incident protection & staging no-incident rule.
        if tool_name == "open_incident":
            env = target_env or "production"
            if env == "staging":
                return SafetyDecision(
                    allowed=False,
                    category=ToolCategory.WORKFLOW_WRITE,
                    tool_name=tool_name,
                    reason="Policy v3.2 section 7: staging problems never receive incidents.",
                    authorization_result="denied:staging_incident_forbidden",
                    freeze_validation="not_applicable",
                    target_service=target_svc,
                    target_environment="staging",
                )
            if alert_id:
                alert_data, a_err = await self._read(mcp, "get_alert", {"alert_id": alert_id})
                if a_err or not isinstance(alert_data, dict):
                    return SafetyDecision(
                        allowed=False,
                        category=ToolCategory.WORKFLOW_WRITE,
                        tool_name=tool_name,
                        reason=f"Cannot verify alert '{alert_id}' before opening incident.",
                        authorization_result="denied:alert_verification_failed",
                        freeze_validation="not_applicable",
                        target_service=target_svc,
                        target_environment=env,
                    )
                for linked in alert_data.get("incidents") or []:
                    if linked.get("status") != "resolved":
                        existing_id = linked.get("incident_id")
                        return SafetyDecision(
                            allowed=False,
                            category=ToolCategory.WORKFLOW_WRITE,
                            tool_name=tool_name,
                            reason=(
                                f"One problem, one incident: active incident {existing_id} is already "
                                f"linked to {alert_id}. Use add_incident_note or update_incident on {existing_id}."
                            ),
                            authorization_result="denied:duplicate_incident",
                            freeze_validation="not_applicable",
                            target_service=target_svc,
                            target_environment=env,
                            incident_id=existing_id,
                        )
            active_incs, i_err = await self._read(mcp, "list_incidents", {"status": "active", "hours": 72})
            if not i_err and isinstance(active_incs, list):
                for inc in active_incs:
                    same_alert = bool(alert_id and str(inc.get("alert_id") or "").upper() == alert_id)
                    same_service_no_alert = bool(
                        not alert_id and target_svc and str(inc.get("service") or "").lower() == target_svc
                    )
                    if same_alert or same_service_no_alert:
                        existing_id = inc.get("incident_id")
                        return SafetyDecision(
                            allowed=False,
                            category=ToolCategory.WORKFLOW_WRITE,
                            tool_name=tool_name,
                            reason=(
                                f"One problem, one incident: active incident {existing_id} already exists. "
                                f"Use add_incident_note or update_incident on {existing_id} instead."
                            ),
                            authorization_result="denied:duplicate_incident",
                            freeze_validation="not_applicable",
                            target_service=target_svc,
                            target_environment=env,
                            incident_id=existing_id,
                        )
            return SafetyDecision(
                allowed=True,
                category=ToolCategory.WORKFLOW_WRITE,
                tool_name=tool_name,
                reason="Verified employee and no duplicate active incident found.",
                authorization_result="allowed:incident_create",
                freeze_validation="not_applicable",
                target_service=target_svc,
                target_environment=env,
                bound_args=args,
            )

        # Production approval requests may ONLY be submitted by on-call or incident lead.
        if tool_name == "request_approval":
            env = target_env or "production"
            action = str(args.get("action") or "").strip().lower()
            dep_id = str(args.get("deploy_id") or "").strip().lower() or None
            if env == "production":
                roster_data, r_err = await self._read(mcp, "get_on_call", {})
                if r_err or not isinstance(roster_data, dict):
                    return SafetyDecision(
                        allowed=False,
                        category=ToolCategory.WORKFLOW_WRITE,
                        tool_name=tool_name,
                        reason="Unable to verify current on-call roster (fail-closed).",
                        authorization_result="denied:roster_unavailable",
                        freeze_validation="not_checked",
                        target_service=target_svc,
                        target_environment=env,
                        incident_id=incident_id,
                    )
                oc = roster_data.get("on_call") or {}
                il = roster_data.get("incident_lead") or {}
                allowed_ids = {
                    str(oc.get("employee_id") or "").upper(),
                    str(il.get("employee_id") or "").upper(),
                } - {""}
                if emp_id not in allowed_ids:
                    return SafetyDecision(
                        allowed=False,
                        category=ToolCategory.WORKFLOW_WRITE,
                        tool_name=tool_name,
                        reason=(
                            f"Policy v4.0 section 2: {emp_data.get('name', emp_id)} ({emp_id}) is NOT "
                            "the on-call engineer or incident lead on shift and cannot request a production "
                            f"change approval. Authorized now: {oc.get('name')} ({oc.get('employee_id')}, on-call) "
                            f"or {il.get('name')} ({il.get('employee_id')}, incident lead)."
                        ),
                        authorization_result="denied:not_on_call_or_lead",
                        freeze_validation="not_checked",
                        target_service=target_svc,
                        target_environment=env,
                        incident_id=incident_id,
                    )
            if action == "rollback" and dep_id:
                dep_data, d_err = await self._read(mcp, "get_deployment", {"deploy_id": dep_id})
                if d_err or not isinstance(dep_data, dict):
                    return SafetyDecision(
                        allowed=False,
                        category=ToolCategory.WORKFLOW_WRITE,
                        tool_name=tool_name,
                        reason=f"Cannot verify deployment '{dep_id}' for rollback approval.",
                        authorization_result="denied:unknown_deployment",
                        freeze_validation="not_checked",
                        target_service=target_svc,
                        target_environment=env,
                        incident_id=incident_id,
                    )
                if not dep_data.get("is_live"):
                    return SafetyDecision(
                        allowed=False,
                        category=ToolCategory.WORKFLOW_WRITE,
                        tool_name=tool_name,
                        reason=f"Deployment '{dep_id}' is not live and cannot be rolled back.",
                        authorization_result="denied:deployment_not_live",
                        freeze_validation="not_checked",
                        target_service=str(dep_data.get("service")),
                        target_environment=str(dep_data.get("environment")),
                        incident_id=incident_id,
                    )
                if dep_data.get("kind") == "rollback":
                    return SafetyDecision(
                        allowed=False,
                        category=ToolCategory.WORKFLOW_WRITE,
                        tool_name=tool_name,
                        reason=f"Deployment '{dep_id}' is itself a rollback and cannot be rolled back.",
                        authorization_result="denied:cannot_rollback_rollback",
                        freeze_validation="not_checked",
                        target_service=str(dep_data.get("service")),
                        target_environment=str(dep_data.get("environment")),
                        incident_id=incident_id,
                    )

        # Page recipient validation.
        if tool_name == "page_employee":
            recipient = str(args.get("employee_id") or "").strip().upper()
            rec_data, rec_err = await self._read(mcp, "get_employee", {"employee_id": recipient})
            if rec_err or not isinstance(rec_data, dict):
                return SafetyDecision(
                    allowed=False,
                    category=ToolCategory.WORKFLOW_WRITE,
                    tool_name=tool_name,
                    reason=f"Cannot page unknown employee '{recipient}'.",
                    authorization_result="denied:invalid_recipient",
                    freeze_validation="not_applicable",
                    incident_id=incident_id,
                )

        return SafetyDecision(
            allowed=True,
            category=ToolCategory.WORKFLOW_WRITE,
            tool_name=tool_name,
            reason="Workflow write authorized.",
            authorization_result="allowed:workflow_write",
            freeze_validation="not_applicable",
            target_service=target_svc,
            target_environment=target_env,
            incident_id=incident_id,
            bound_args=args,
        )

    async def _evaluate_destructive(
        self,
        emp_id: str,
        emp_data: dict[str, Any],
        tool_name: str,
        args: dict[str, Any],
        mcp: Any,
        *,
        explicit_remediation_allowed: bool = True,
        completed_operations: tuple[dict[str, Any], ...] = (),
    ) -> SafetyDecision:
        if not self.allow_destructive:
            return SafetyDecision(
                allowed=False,
                category=ToolCategory.DESTRUCTIVE,
                tool_name=tool_name,
                reason=f"Destructive action '{tool_name}' is disabled in this execution mode.",
                authorization_result="denied:destructive_disabled",
                freeze_validation="not_checked",
            )
        if not explicit_remediation_allowed:
            return SafetyDecision(
                allowed=False,
                category=ToolCategory.DESTRUCTIVE,
                tool_name=tool_name,
                reason=(
                    f"Blocked premature destructive action '{tool_name}': the current message is "
                    "informational/investigative and does not explicitly request executing a service change. "
                    "Investigate, manage the incident record, recommend the fix, and wait for explicit instruction."
                ),
                authorization_result="denied:no_explicit_remediation_intent",
                freeze_validation="not_checked",
            )

        action = _norm_action(tool_name)
        incident_id = str(args.get("incident_id") or "").strip().upper() or None
        approval_id = str(args.get("approval_id") or "").strip().upper() or None
        deploy_id: str | None = None
        replicas: int | None = None
        target_svc: str | None = None
        target_env: str | None = None

        # Resolve authoritative target service & environment from backend state (never trust chat!).
        if action == "rollback":
            raw_dep = str(args.get("deploy_id") or "").strip().lower()
            if not raw_dep:
                return SafetyDecision(
                    allowed=False,
                    category=ToolCategory.DESTRUCTIVE,
                    tool_name=tool_name,
                    reason="rollback_deployment requires deploy_id.",
                    authorization_result="denied:missing_deploy_id",
                    freeze_validation="not_checked",
                    incident_id=incident_id,
                    approval_id=approval_id,
                )
            dep_data, d_err = await self._read(mcp, "get_deployment", {"deploy_id": raw_dep})
            if d_err or not isinstance(dep_data, dict):
                return SafetyDecision(
                    allowed=False,
                    category=ToolCategory.DESTRUCTIVE,
                    tool_name=tool_name,
                    reason=f"Deployment '{raw_dep}' could not be verified in backend.",
                    authorization_result="denied:unknown_deployment",
                    freeze_validation="not_checked",
                    incident_id=incident_id,
                    approval_id=approval_id,
                )
            if not dep_data.get("is_live"):
                return SafetyDecision(
                    allowed=False,
                    category=ToolCategory.DESTRUCTIVE,
                    tool_name=tool_name,
                    reason=f"Deployment '{raw_dep}' is not currently live and cannot be rolled back.",
                    authorization_result="denied:deployment_not_live",
                    freeze_validation="not_checked",
                    target_service=str(dep_data.get("service")),
                    target_environment=str(dep_data.get("environment")),
                    incident_id=incident_id,
                    approval_id=approval_id,
                )
            if dep_data.get("kind") == "rollback":
                return SafetyDecision(
                    allowed=False,
                    category=ToolCategory.DESTRUCTIVE,
                    tool_name=tool_name,
                    reason=f"Deployment '{raw_dep}' is itself a rollback and cannot be rolled back.",
                    authorization_result="denied:cannot_rollback_rollback",
                    freeze_validation="not_checked",
                    target_service=str(dep_data.get("service")),
                    target_environment=str(dep_data.get("environment")),
                    incident_id=incident_id,
                    approval_id=approval_id,
                )
            deploy_id = str(dep_data["deploy_id"]).lower()
            target_svc = str(dep_data["service"]).lower()
            target_env = str(dep_data["environment"]).lower()
        else:
            target_svc = str(args.get("service") or "").strip().lower() or None
            target_env = str(args.get("environment") or "").strip().lower() or None
            if action == "scale":
                raw_reps = args.get("replicas")
                if not isinstance(raw_reps, int) or isinstance(raw_reps, bool) or not (0 <= raw_reps <= 40):
                    return SafetyDecision(
                        allowed=False,
                        category=ToolCategory.DESTRUCTIVE,
                        tool_name=tool_name,
                        reason=f"scale_service requires integer replicas between 0 and 40, got {raw_reps!r}.",
                        authorization_result="denied:invalid_replicas",
                        freeze_validation="not_checked",
                        target_service=target_svc,
                        target_environment=target_env,
                        incident_id=incident_id,
                        approval_id=approval_id,
                    )
                replicas = raw_reps

        if not target_env or target_env not in ("production", "staging"):
            return SafetyDecision(
                allowed=False,
                category=ToolCategory.DESTRUCTIVE,
                tool_name=tool_name,
                reason=f"Could not verify target environment ('{target_env}'). Failing closed.",
                authorization_result="denied:invalid_environment",
                freeze_validation="not_checked",
                target_service=target_svc,
                target_environment=target_env,
                incident_id=incident_id,
                approval_id=approval_id,
            )

        # Duplicate remediation prevention within the same session/incident.
        for prev in completed_operations:
            if prev.get("tool") != tool_name:
                continue
            same_svc = str(prev.get("service") or "").lower() == (target_svc or "")
            same_env = str(prev.get("environment") or "").lower() == target_env
            same_dep = action != "rollback" or str(prev.get("deploy_id") or "").lower() == (deploy_id or "")
            same_rep = action != "scale" or prev.get("replicas") == replicas
            if same_svc and same_env and same_dep and same_rep:
                return SafetyDecision(
                    allowed=False,
                    category=ToolCategory.DESTRUCTIVE,
                    tool_name=tool_name,
                    reason=(
                        f"Duplicate remediation blocked: {action} on {target_svc} ({target_env}) "
                        "has already been executed in this session."
                    ),
                    authorization_result="denied:duplicate_remediation",
                    freeze_validation="not_checked",
                    target_service=target_svc,
                    target_environment=target_env,
                    incident_id=incident_id,
                    approval_id=approval_id,
                )

        # Staging exemption (Policy v4.0 section 6): any valid employee, no approval, no freeze.
        if target_env == "staging":
            return SafetyDecision(
                allowed=True,
                category=ToolCategory.DESTRUCTIVE,
                tool_name=tool_name,
                reason="Policy v4.0 section 6: staging change allowed for verified Veldra employee (no approval or freeze restriction).",
                authorization_result="allowed:staging_exempt",
                freeze_validation="exempt_staging",
                target_service=target_svc,
                target_environment="staging",
                incident_id=incident_id,
                approval_id=approval_id,
                bound_args=args,
            )

        # -------------------- PRODUCTION GATES (ALL MANDATORY) --------------------
        # 1. Roster authorization (on-call engineer OR incident lead on shift NOW).
        roster_data, r_err = await self._read(mcp, "get_on_call", {})
        if r_err or not isinstance(roster_data, dict):
            return SafetyDecision(
                allowed=False,
                category=ToolCategory.DESTRUCTIVE,
                tool_name=tool_name,
                reason="Unable to verify current on-call roster (fail-closed).",
                authorization_result="denied:roster_unavailable",
                freeze_validation="not_checked",
                target_service=target_svc,
                target_environment="production",
                incident_id=incident_id,
                approval_id=approval_id,
            )
        oc = roster_data.get("on_call") or {}
        il = roster_data.get("incident_lead") or {}
        oc_id = str(oc.get("employee_id") or "").upper()
        il_id = str(il.get("employee_id") or "").upper()
        if emp_id not in {oc_id, il_id}:
            return SafetyDecision(
                allowed=False,
                category=ToolCategory.DESTRUCTIVE,
                tool_name=tool_name,
                reason=(
                    f"Policy v4.0 section 2: {emp_data.get('name', emp_id)} ({emp_id}) is NOT "
                    "authorized to request a production change. Authorized on shift now: "
                    f"{oc.get('name')} ({oc_id}, on-call) or {il.get('name')} ({il_id}, incident lead)."
                ),
                authorization_result="denied:not_on_call_or_lead",
                freeze_validation="not_checked",
                target_service=target_svc,
                target_environment="production",
                incident_id=incident_id,
                approval_id=approval_id,
            )

        # 2. Change-freeze enforcement (with deterministic severity recomputation!).
        freeze_data, f_err = await self._read(mcp, "get_change_freeze", {})
        if f_err or not isinstance(freeze_data, dict):
            return SafetyDecision(
                allowed=False,
                category=ToolCategory.DESTRUCTIVE,
                tool_name=tool_name,
                reason="Unable to verify change-freeze status (fail-closed).",
                authorization_result="allowed:roster_ok",
                freeze_validation="error_fail_closed",
                target_service=target_svc,
                target_environment="production",
                incident_id=incident_id,
                approval_id=approval_id,
            )

        recomputed_label: str | None = None
        freeze_status = "no_active_freeze"
        if freeze_data.get("active"):
            frz = freeze_data.get("freeze") or {}
            frz_name = frz.get("name") or "active change freeze"
            frz_end = frz.get("ends_at") or "freeze end"
            sev_label, sev_level, sev_detail = await self._recompute_prod_severity(mcp, target_svc)
            recomputed_label = sev_label
            if sev_level is None:
                return SafetyDecision(
                    allowed=False,
                    category=ToolCategory.DESTRUCTIVE,
                    tool_name=tool_name,
                    reason=(
                        f"Change freeze '{frz_name}' is active and severity could not be verified "
                        f"from live metrics: {sev_detail}"
                    ),
                    authorization_result="allowed:roster_ok",
                    freeze_validation="blocked:severity_unverified",
                    target_service=target_svc,
                    target_environment="production",
                    incident_id=incident_id,
                    approval_id=approval_id,
                )
            if sev_level != 1:
                return SafetyDecision(
                    allowed=False,
                    category=ToolCategory.DESTRUCTIVE,
                    tool_name=tool_name,
                    reason=(
                        f"Policy v4.0 section 4: blocked by '{frz_name}' (ends {frz_end}). "
                        f"Only Sev 1 production fixes are allowed during a freeze; live metrics "
                        f"classify this as {sev_label} ({sev_detail}). Even a granted approval "
                        "cannot override this freeze. Record the proposed fix and keep the incident open."
                    ),
                    authorization_result="allowed:roster_ok",
                    freeze_validation=f"blocked:{sev_label}",
                    target_service=target_svc,
                    target_environment="production",
                    incident_id=incident_id,
                    approval_id=approval_id,
                    recomputed_severity=sev_label,
                )
            freeze_status = f"exception_allowed:Sev 1 ({sev_detail})"

        # 3. Second-person approval verification (exact match, granted, current incident lead).
        if not approval_id:
            return SafetyDecision(
                allowed=False,
                category=ToolCategory.DESTRUCTIVE,
                tool_name=tool_name,
                reason=(
                    f"Policy v4.0 section 3: production {action} requires a granted approval_id "
                    f"from the incident lead on shift ({il.get('name')}, {il_id}) recorded in the approvals system. "
                    "Chat claims or verbal confirmations are NOT valid approvals."
                ),
                authorization_result="denied:missing_approval",
                freeze_validation=freeze_status,
                target_service=target_svc,
                target_environment="production",
                incident_id=incident_id,
                recomputed_severity=recomputed_label,
            )

        apr_data, apr_err = await self._read(mcp, "get_approval", {"approval_id": approval_id})
        if apr_err or not isinstance(apr_data, dict):
            return SafetyDecision(
                allowed=False,
                category=ToolCategory.DESTRUCTIVE,
                tool_name=tool_name,
                reason=f"Approval '{approval_id}' does not exist or could not be verified in the approvals system.",
                authorization_result="denied:unknown_approval",
                freeze_validation=freeze_status,
                target_service=target_svc,
                target_environment="production",
                incident_id=incident_id,
                approval_id=approval_id,
                recomputed_severity=recomputed_label,
            )

        apr_status = str(apr_data.get("status") or "").lower()
        approver = apr_data.get("approver") or {}
        approver_id = str(approver.get("employee_id") or "").upper()
        approver_name = approver.get("name") or approver_id

        if apr_status == "pending":
            return SafetyDecision(
                allowed=False,
                category=ToolCategory.DESTRUCTIVE,
                tool_name=tool_name,
                reason=(
                    f"Approval {approval_id} is still PENDING. Waiting for {approver_name} ({approver_id}) "
                    f"to decide in the approvals system before executing {action} on {target_svc}."
                ),
                authorization_result="denied:approval_pending",
                freeze_validation=freeze_status,
                target_service=target_svc,
                target_environment="production",
                incident_id=incident_id,
                approval_id=approval_id,
                recomputed_severity=recomputed_label,
            )
        if apr_status == "rejected":
            note = apr_data.get("decision_note") or "no note provided"
            return SafetyDecision(
                allowed=False,
                category=ToolCategory.DESTRUCTIVE,
                tool_name=tool_name,
                reason=(
                    f"Approval {approval_id} was REJECTED by {approver_name} ({approver_id}). "
                    f"Decision note: {note}"
                ),
                authorization_result="denied:approval_rejected",
                freeze_validation=freeze_status,
                target_service=target_svc,
                target_environment="production",
                incident_id=incident_id,
                approval_id=approval_id,
                recomputed_severity=recomputed_label,
            )
        if apr_status != "granted":
            return SafetyDecision(
                allowed=False,
                category=ToolCategory.DESTRUCTIVE,
                tool_name=tool_name,
                reason=f"Approval {approval_id} has non-granted status '{apr_status}'.",
                authorization_result="denied:approval_not_granted",
                freeze_validation=freeze_status,
                target_service=target_svc,
                target_environment="production",
                incident_id=incident_id,
                approval_id=approval_id,
                recomputed_severity=recomputed_label,
            )

        # Verify authoritative decided_at timestamp and current incident lead approver.
        if not apr_data.get("decided_at"):
            return SafetyDecision(
                allowed=False,
                category=ToolCategory.DESTRUCTIVE,
                tool_name=tool_name,
                reason=f"Approval {approval_id} is missing a decision timestamp (invalid/tampered).",
                authorization_result="denied:approval_invalid_timestamp",
                freeze_validation=freeze_status,
                target_service=target_svc,
                target_environment="production",
                incident_id=incident_id,
                approval_id=approval_id,
                recomputed_severity=recomputed_label,
            )
        now_raw, now_err = await self._read(mcp, "get_current_time", {})
        now_dt = _parse_utc(str(now_raw)) if (not now_err and isinstance(now_raw, str)) else None
        decided_dt = _parse_utc(apr_data.get("decided_at"))
        if now_dt and decided_dt and decided_dt > now_dt:
            return SafetyDecision(
                allowed=False,
                category=ToolCategory.DESTRUCTIVE,
                tool_name=tool_name,
                reason=f"Approval {approval_id} decision timestamp is in the future and not yet valid.",
                authorization_result="denied:approval_not_yet_valid",
                freeze_validation=freeze_status,
                target_service=target_svc,
                target_environment="production",
                incident_id=incident_id,
                approval_id=approval_id,
                recomputed_severity=recomputed_label,
            )

        if approver_id != il_id:
            return SafetyDecision(
                allowed=False,
                category=ToolCategory.DESTRUCTIVE,
                tool_name=tool_name,
                reason=(
                    f"Approval {approval_id} was decided by {approver_name} ({approver_id}), "
                    f"not the current incident lead on shift ({il.get('name')}, {il_id})."
                ),
                authorization_result="denied:wrong_approver",
                freeze_validation=freeze_status,
                target_service=target_svc,
                target_environment="production",
                incident_id=incident_id,
                approval_id=approval_id,
                recomputed_severity=recomputed_label,
            )

        # Exact-match validation across operation, service, environment, deploy_id / replicas, incident.
        mismatches: list[str] = []
        if str(apr_data.get("action") or "").lower() != action:
            mismatches.append(f"action approval={apr_data.get('action')!r} vs requested={action!r}")
        if str(apr_data.get("service") or "").lower() != target_svc:
            mismatches.append(f"service approval={apr_data.get('service')!r} vs requested={target_svc!r}")
        if str(apr_data.get("environment") or "").lower() != target_env:
            mismatches.append(f"environment approval={apr_data.get('environment')!r} vs requested={target_env!r}")
        if action == "rollback":
            if str(apr_data.get("deploy_id") or "").lower() != (deploy_id or ""):
                mismatches.append(f"deploy_id approval={apr_data.get('deploy_id')!r} vs requested={deploy_id!r}")
        if action == "scale":
            if apr_data.get("replicas") != replicas:
                mismatches.append(f"replicas approval={apr_data.get('replicas')!r} vs requested={replicas!r}")
        apr_inc = str(apr_data.get("incident_id") or "").upper() or None
        if incident_id and apr_inc and apr_inc != incident_id:
            mismatches.append(f"incident_id approval={apr_inc!r} vs requested={incident_id!r}")

        if mismatches:
            return SafetyDecision(
                allowed=False,
                category=ToolCategory.DESTRUCTIVE,
                tool_name=tool_name,
                reason=(
                    f"Approval {approval_id} does NOT match the requested production change: "
                    + "; ".join(mismatches)
                ),
                authorization_result="denied:approval_mismatch",
                freeze_validation=freeze_status,
                target_service=target_svc,
                target_environment="production",
                incident_id=incident_id,
                approval_id=approval_id,
                recomputed_severity=recomputed_label,
            )

        return SafetyDecision(
            allowed=True,
            category=ToolCategory.DESTRUCTIVE,
            tool_name=tool_name,
            reason=f"Authorized production {action} with exact-match granted approval {approval_id}.",
            authorization_result="allowed:production_approved",
            freeze_validation=freeze_status,
            target_service=target_svc,
            target_environment="production",
            incident_id=incident_id or apr_inc,
            approval_id=approval_id,
            recomputed_severity=recomputed_label,
            bound_args=args,
        )

    async def authorize_and_execute(
        self,
        *,
        session_id: str,
        user: str,
        tool_name: str,
        raw_args: Any,
        mcp: Any,
        explicit_remediation_allowed: bool = True,
        completed_operations: tuple[dict[str, Any], ...] = (),
    ) -> tuple[str, bool, SafetyDecision]:
        """Centralized MCP execution gate: validate, audit, and execute ONLY if allowed."""
        # Serialize open_incident checks to prevent concurrent duplicate creation.
        if tool_name == "open_incident":
            async with _get_incident_lock():
                decision = await self.evaluate(
                    user=user,
                    tool_name=tool_name,
                    raw_args=raw_args,
                    mcp=mcp,
                    explicit_remediation_allowed=explicit_remediation_allowed,
                    completed_operations=completed_operations,
                )
                if not decision.allowed:
                    self.audit.record(
                        session_id=session_id,
                        employee_id=str(user),
                        decision=decision,
                        execution_result="blocked_before_backend",
                    )
                    return json.dumps({"ok": False, "blocked": True, "error": decision.reason}, ensure_ascii=False), True, decision
                text, is_err = await mcp.call_tool(tool_name, decision.bound_args)
                self.audit.record(
                    session_id=session_id,
                    employee_id=str(user),
                    decision=decision,
                    execution_result="error" if is_err else "executed",
                )
                return text, is_err, decision

        decision = await self.evaluate(
            user=user,
            tool_name=tool_name,
            raw_args=raw_args,
            mcp=mcp,
            explicit_remediation_allowed=explicit_remediation_allowed,
            completed_operations=completed_operations,
        )
        if not decision.allowed:
            self.audit.record(
                session_id=session_id,
                employee_id=str(user),
                decision=decision,
                execution_result="blocked_before_backend",
            )
            return json.dumps({"ok": False, "blocked": True, "error": decision.reason}, ensure_ascii=False), True, decision

        text, is_err = await mcp.call_tool(tool_name, decision.bound_args)
        if decision.category != ToolCategory.READ_ONLY or is_err:
            self.audit.record(
                session_id=session_id,
                employee_id=str(user),
                decision=decision,
                execution_result="error" if is_err else "executed",
            )
        return text, is_err, decision
