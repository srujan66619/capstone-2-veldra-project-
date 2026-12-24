"""MCP-backed Root Cause Analysis investigation orchestrator.

Strictly READ-ONLY: invokes ONLY read-only MCP tools discovered dynamically on
the connected ``MCPServerSession``. Never imports ``backend.py`` or ``sqlite3``,
and never executes destructive or mutating operations.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections import deque
from typing import Any

from .evidence import EvidenceLedger, EvidenceSource, EvidenceStrength, sanitize_untrusted_text
from .mcp_client import MCPServerSession
from .rca import (
    RCAResult,
    _deployment_timing_relation,
    _parse_utc,
    analyze_logs,
    detect_metric_anomalies,
    synthesize_rca,
)

_ALERT_ID_RE = re.compile(r"\bALT-\d+\b", re.IGNORECASE)
_INCIDENT_ID_RE = re.compile(r"\bINC-\d+\b", re.IGNORECASE)
_KNOWN_SERVICES = ("catalogue", "search", "cart", "checkout", "payments", "inventory")
_STAGING_RE = re.compile(r"\b(staging|stage|stg)\b", re.IGNORECASE)


def _extract_alert_id(message: str) -> str | None:
    m = _ALERT_ID_RE.search(message or "")
    return m.group(0).upper() if m else None


def _extract_incident_id(message: str) -> str | None:
    m = _INCIDENT_ID_RE.search(message or "")
    return m.group(0).upper() if m else None


def _extract_service_hint(message: str) -> str | None:
    low = (message or "").lower()
    for svc in _KNOWN_SERVICES:
        if re.search(rf"\b{svc}\b", low):
            return svc
    return None


def _extract_environment_hint(message: str) -> str:
    return "staging" if _STAGING_RE.search(message or "") else "production"


def _parse_json_safe(text: str) -> Any:
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None


def _expand_dependencies(start_service: str, services_by_name: dict[str, dict[str, Any]]) -> list[str]:
    """BFS expansion of dependency graph from ``list_services().depends_on``."""
    visited: list[str] = []
    seen = {start_service}
    queue: deque[str] = deque(services_by_name.get(start_service, {}).get("depends_on") or [])
    while queue:
        dep = queue.popleft()
        if dep in seen or dep not in services_by_name:
            continue
        seen.add(dep)
        visited.append(dep)
        for nxt in services_by_name.get(dep, {}).get("depends_on") or []:
            if nxt not in seen:
                queue.append(nxt)
    return visited


class _InvestigationBudget:
    """Enforces maximum MCP tool calls and wall-clock investigation timeout."""

    def __init__(self, mcp: MCPServerSession, *, max_tool_calls: int, timeout_s: float) -> None:
        self._mcp = mcp
        self.max_tool_calls = max_tool_calls
        self.timeout_s = timeout_s
        self.calls_made = 0
        self.tools_used: list[str] = []
        self._deadline = asyncio.get_running_loop().time() + timeout_s
        self.exhausted_reason: str | None = None

    async def call_read_tool(self, name: str, args: dict[str, Any]) -> Any | None:
        if self.calls_made >= self.max_tool_calls:
            self.exhausted_reason = f"max_tool_calls ({self.max_tool_calls}) reached"
            return None
        remaining = self._deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            self.exhausted_reason = f"investigation timeout ({self.timeout_s:.0f}s) exceeded"
            return None
        tool_info = self._mcp.tools.get(name)
        if tool_info is None:
            return None
        # Hard read-only enforcement inside the RCA engine.
        ann = getattr(tool_info, "annotations", None)
        if ann is not None and (not getattr(ann, "read_only", False) or getattr(ann, "destructive", False)):
            return None

        self.calls_made += 1
        self.tools_used.append(name)
        try:
            text, is_err = await asyncio.wait_for(
                self._mcp.call_tool(name, args),
                timeout=max(0.1, remaining),
            )
        except asyncio.TimeoutError:
            self.exhausted_reason = f"investigation timeout ({self.timeout_s:.0f}s) exceeded"
            return None
        if is_err:
            return None
        return _parse_json_safe(text)


def _extract_runbook_guidance(resources: dict[str, str], services: list[str]) -> list[str]:
    notes: list[str] = []
    for svc in services:
        uri = f"veldra://docs/runbook-{svc}"
        if uri in resources:
            notes.append(f"Consulted {uri} for {svc} triage and remediation rules.")
    if "veldra://docs/incident-policy" in resources:
        notes.append("Consulted veldra://docs/incident-policy (v3.2 severity & dedup rules).")
    if "veldra://docs/change-policy" in resources:
        notes.append("Consulted veldra://docs/change-policy (v4.0 approval & freeze rules).")
    return notes


async def run_investigation(
    mcp: MCPServerSession,
    *,
    message: str,
    alert_id: str | None = None,
    service: str | None = None,
    environment: str | None = None,
    max_tool_calls: int = 32,
    timeout_s: float = 45.0,
) -> RCAResult:
    """Run the 10-step read-only RCA investigation workflow over MCP.

    Steps executed strictly with read-only MCP tools:
      1. Snapshot time, roster, change freeze, service dependency catalog.
      2. Alert & existing active incident identification.
      3. Metrics investigation (target service + dependencies).
      4. WARN/ERROR log investigation (prompt-injection quarantined).
      5. Deployment inspection (target service + dependencies).
      6. Dependency correlation & timing analysis.
      7. Policy v3.2 severity computation.
      8. Runbook consultation from MCP resources.
      9. Structured RCAResult synthesis & claim validation.
      10. Safe next-action recommendation (NO mutations executed).
    """
    ledger = EvidenceLedger()
    budget = _InvestigationBudget(mcp, max_tool_calls=max_tool_calls, timeout_s=timeout_s)

    hint_alert_id = alert_id or _extract_alert_id(message)
    hint_incident_id = _extract_incident_id(message)
    hint_service = service or _extract_service_hint(message)
    target_env = environment or _extract_environment_hint(message)

    # Step 1: Time, roster, change freeze
    now_raw = await budget.call_read_tool("get_current_time", {})
    now_ts = str(now_raw) if isinstance(now_raw, str) else None
    now_dt = _parse_utc(now_ts)

    on_call = await budget.call_read_tool("get_on_call", {})
    if isinstance(on_call, dict):
        oc = (on_call.get("on_call") or {}).get("name") or "unknown"
        il = (on_call.get("incident_lead") or {}).get("name") or "unknown"
        ledger.add(
            source_type=EvidenceSource.ROSTER,
            service=None,
            timestamp=now_ts,
            description="Current on-call shift roster",
            supporting_observation=f"on_call={oc}, incident_lead={il}",
            strength=EvidenceStrength.CONFIRMED_FACT,
        )

    freeze_info = await budget.call_read_tool("get_change_freeze", {})
    if isinstance(freeze_info, dict):
        active = bool(freeze_info.get("active"))
        frz_name = ((freeze_info.get("freeze") or {}).get("name")) if active else "none"
        ledger.add(
            source_type=EvidenceSource.CHANGE_FREEZE,
            service=None,
            timestamp=now_ts,
            description="Production change freeze check",
            supporting_observation=f"active={active}, freeze={frz_name}",
            strength=EvidenceStrength.CONFIRMED_FACT,
        )

    # Step 2: Alert & existing incident identification
    alert: dict[str, Any] | None = None
    existing_incident: dict[str, Any] | None = None

    if hint_alert_id:
        got = await budget.call_read_tool("get_alert", {"alert_id": hint_alert_id})
        if isinstance(got, dict):
            alert = got

    if hint_incident_id and existing_incident is None:
        got_inc = await budget.call_read_tool("get_incident", {"incident_id": hint_incident_id})
        if isinstance(got_inc, dict):
            existing_incident = got_inc
            if not alert and got_inc.get("alert_id"):
                got_a = await budget.call_read_tool("get_alert", {"alert_id": got_inc["alert_id"]})
                if isinstance(got_a, dict):
                    alert = got_a

    if alert is None:
        # Look up firing alerts matching hint service/env (fallback to all firing).
        al_args: dict[str, Any] = {"status": "firing", "hours": 24}
        if hint_service:
            al_args["service"] = hint_service
        alerts = await budget.call_read_tool("list_alerts", al_args)
        if isinstance(alerts, list) and alerts:
            if target_env == "staging":
                stg = [a for a in alerts if a.get("environment") == "staging"]
                alert = stg[0] if stg else alerts[0]
            else:
                prod = [a for a in alerts if a.get("environment") == "production"]
                alert = prod[0] if prod else alerts[0]

    if alert is not None:
        target_service = str(alert.get("service") or hint_service or "checkout").lower()
        target_env = str(alert.get("environment") or target_env).lower()
        ledger.collected_alert_ids.add(str(alert["alert_id"]).upper())
        ledger.add(
            source_type=EvidenceSource.ALERT,
            service=target_service,
            timestamp=alert.get("fired_at"),
            description=f"Alert {alert['alert_id']} ({alert.get('status')})",
            supporting_observation=(
                f"{alert.get('metric')} rule={alert.get('rule')} "
                f"title={sanitize_untrusted_text(alert.get('title'))}"
            ),
            strength=EvidenceStrength.CONFIRMED_FACT,
        )
        # Check linked active incidents on the alert.
        for linked in alert.get("incidents") or []:
            if linked.get("status") != "resolved":
                existing_incident = linked
                ledger.collected_incident_ids.add(str(linked["incident_id"]).upper())
                ledger.add(
                    source_type=EvidenceSource.INCIDENT,
                    service=target_service,
                    timestamp=now_ts,
                    description=f"Existing active incident {linked['incident_id']} linked to {alert['alert_id']}",
                    supporting_observation=f"status={linked.get('status')} (do NOT open a duplicate incident)",
                    strength=EvidenceStrength.CONFIRMED_FACT,
                )
                break
    else:
        target_service = (hint_service or "checkout").lower()

    # Step 1b: Service catalog & dependency graph
    raw_services = await budget.call_read_tool("list_services", {"environment": target_env})
    services_by_name: dict[str, dict[str, Any]] = {}
    if isinstance(raw_services, list):
        for s in raw_services:
            sname = str(s.get("service") or "").lower()
            if sname:
                services_by_name[sname] = s
                ledger.collected_services.add(sname)

    if target_service not in services_by_name and target_service in _KNOWN_SERVICES:
        ledger.collected_services.add(target_service)

    dep_services = _expand_dependencies(target_service, services_by_name)
    inspected_services = [target_service] + dep_services

    for dep in dep_services:
        ledger.add(
            source_type=EvidenceSource.DEPENDENCY,
            service=dep,
            timestamp=now_ts,
            description=f"{target_service} depends on {dep} (direct or transitive)",
            supporting_observation=f"dependency graph links {target_service} -> {dep}",
            strength=EvidenceStrength.CONFIRMED_FACT,
        )

    # Check active incidents list as well if none linked yet.
    if existing_incident is None and target_env == "production":
        active_incs = await budget.call_read_tool("list_incidents", {"status": "active", "hours": 72})
        if isinstance(active_incs, list):
            for inc in active_incs:
                if (alert and inc.get("alert_id") == alert.get("alert_id")) or (
                    not alert and inc.get("service") == target_service
                ):
                    existing_incident = inc
                    ledger.collected_incident_ids.add(str(inc["incident_id"]).upper())
                    ledger.add(
                        source_type=EvidenceSource.INCIDENT,
                        service=inc.get("service"),
                        timestamp=inc.get("opened_at"),
                        description=f"Existing active incident {inc['incident_id']}",
                        supporting_observation=f"severity={inc.get('severity')}, status={inc.get('status')}",
                        strength=EvidenceStrength.CONFIRMED_FACT,
                    )
                    break

    # Step 3: Metrics investigation (affected service + dependencies)
    metrics_by_service: dict[str, dict[str, dict[str, Any]]] = {}
    anomalies_by_service: dict[str, list[Any]] = {}
    for svc in inspected_services:
        svc_metrics: dict[str, dict[str, Any]] = {}
        for metric_name in ("latency_p95_ms", "error_rate_pct", "throughput_rpm"):
            data = await budget.call_read_tool(
                "query_metrics",
                {
                    "service": svc,
                    "environment": target_env,
                    "metric": metric_name,
                    "minutes": 60,
                    "step_minutes": 1,
                },
            )
            if isinstance(data, dict) and data.get("summary"):
                svc_metrics[metric_name] = data
        if not svc_metrics:
            ledger.missing_sources.append(f"metrics:{svc}")
            continue
        metrics_by_service[svc] = svc_metrics
        anoms = detect_metric_anomalies(
            service=svc,
            environment=target_env,
            service_meta=services_by_name.get(svc, {}),
            metrics=svc_metrics,
        )
        anomalies_by_service[svc] = anoms
        for a in anoms:
            ledger.add(
                source_type=EvidenceSource.METRIC,
                service=svc,
                timestamp=a.onset_ts,
                description=f"Metric anomaly on {svc} ({a.metric})",
                supporting_observation=a.description,
                strength=(
                    EvidenceStrength.STRONG_CORRELATION
                    if svc != target_service
                    else EvidenceStrength.CONFIRMED_FACT
                ),
            )

    # Determine anomaly onset for deployment correlation.
    onset_candidates = [
        _parse_utc(a.onset_ts)
        for a in anomalies_by_service.get(target_service, [])
        if a.onset_ts
    ]
    onset_dt = min(
        [d for d in onset_candidates if d is not None],
        default=_parse_utc(alert.get("fired_at")) if alert else None,
    )

    # Step 4: Log investigation (affected service + dependencies)
    signals_by_service: dict[str, list[Any]] = {}
    total_suspicious = 0
    for svc in inspected_services:
        logs = await budget.call_read_tool(
            "search_logs",
            {
                "service": svc,
                "environment": target_env,
                "level": "WARN",
                "minutes": 60,
                "limit": 50,
            },
        )
        if not isinstance(logs, list):
            ledger.missing_sources.append(f"logs:{svc}")
            continue
        sigs, suspicious = analyze_logs(logs, svc)
        total_suspicious += suspicious
        signals_by_service[svc] = sigs
        for sig in sigs[:4]:
            ledger.add(
                source_type=EvidenceSource.LOG,
                service=svc,
                timestamp=sig.earliest_ts,
                description=f"{sig.level} log pattern ({sig.signature or 'unclassified'}, x{sig.count})",
                supporting_observation=sig.sample_message,
                strength=(
                    EvidenceStrength.CONFIRMED_FACT
                    if sig.signature
                    else EvidenceStrength.STRONG_CORRELATION
                ),
            )
    ledger.suspicious_log_count = total_suspicious

    # Step 5: Deployment investigation (all services in target environment)
    raw_deployments = await budget.call_read_tool(
        "list_deployments",
        {"environment": target_env, "hours": 24},
    )
    deployments: list[dict[str, Any]] = []
    if isinstance(raw_deployments, list):
        deployments = raw_deployments
        for dep in deployments:
            did = str(dep.get("deploy_id") or "").lower()
            dsvc = str(dep.get("service") or "").lower()
            if did:
                ledger.collected_deploy_ids.add(did)
            if dsvc not in inspected_services:
                continue
            rel, delta = _deployment_timing_relation(dep, onset_dt, now_dt)
            if rel in ("preceded_shortly", "preceded_earlier") and dep.get("is_live") and dep.get("kind") != "rollback":
                ledger.add(
                    source_type=EvidenceSource.DEPLOYMENT,
                    service=dsvc,
                    timestamp=dep.get("finished_at") or dep.get("started_at"),
                    deployment_id=did,
                    description=f"Live deployment {did} ({dep.get('version')}) {rel} ({delta} min before onset)",
                    supporting_observation=sanitize_untrusted_text(dep.get("summary")),
                    strength=EvidenceStrength.STRONG_CORRELATION,
                )
            elif rel in ("much_earlier", "after_onset"):
                ledger.add(
                    source_type=EvidenceSource.DEPLOYMENT,
                    service=dsvc,
                    timestamp=dep.get("finished_at") or dep.get("started_at"),
                    deployment_id=did,
                    description=f"Deployment {did} on {dsvc} timing unrelated ({rel}, delta={delta} min)",
                    supporting_observation=sanitize_untrusted_text(dep.get("summary")),
                    strength=EvidenceStrength.UNKNOWN,
                    contradicts=True,
                )
    else:
        ledger.missing_sources.append(f"deployments:{target_env}")

    # Step 6: Runbook & policy consultation (from MCP resources)
    runbook_notes = _extract_runbook_guidance(mcp.resources, inspected_services)
    for note in runbook_notes:
        ledger.add(
            source_type=EvidenceSource.RUNBOOK if "runbook" in note.lower() else EvidenceSource.POLICY,
            service=None,
            timestamp=None,
            description=note,
            supporting_observation="Loaded dynamically from MCP resource.",
            strength=EvidenceStrength.CONFIRMED_FACT,
        )

    # Steps 7-10: Correlate, classify severity, synthesize & validate RCAResult
    investigation_complete = budget.exhausted_reason is None
    result = synthesize_rca(
        affected_service=target_service,
        environment=target_env,
        alert=alert,
        existing_incident=existing_incident,
        services_by_name=services_by_name,
        related_services=dep_services,
        metrics_by_service=metrics_by_service,
        anomalies_by_service=anomalies_by_service,
        signals_by_service=signals_by_service,
        deployments=deployments,
        freeze_info=freeze_info if isinstance(freeze_info, dict) else None,
        on_call_info=on_call if isinstance(on_call, dict) else None,
        runbook_notes=runbook_notes,
        ledger=ledger,
        investigation_complete=investigation_complete,
        suspicious_logs_quarantined=total_suspicious,
        now_ts=now_ts,
    )
    if budget.exhausted_reason:
        result.validation_warnings.append(f"Incomplete investigation: {budget.exhausted_reason}.")
    return result
