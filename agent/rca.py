"""Policy-grounded RCA correlation, severity classification, and synthesis.

Uses ONLY real Veldra metrics (`latency_p95_ms`, `error_rate_pct`,
`throughput_rpm`), service dependency metadata, logs, deployments, alerts,
Policy v3.2, Policy v4.0, and the checkout/payments runbooks.
"""

from __future__ import annotations

import datetime as dt
import re
from collections import Counter
from dataclasses import asdict, dataclass, field
from typing import Any

from .evidence import (
    EvidenceLedger,
    EvidenceSource,
    EvidenceStrength,
    detect_suspicious_instruction,
    sanitize_untrusted_text,
    validate_rca_claims,
)

# Normal baseline noise documented in runbook_checkout.md
_NORMAL_NOISE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"card declined by issuer", re.IGNORECASE),
)

# Runbook & general operational error signatures (generic, no task IDs hardcoded).
_LOG_SIGNATURES: tuple[tuple[str, re.Pattern[str], str, str], ...] = (
    (
        "worker_pool_deadlock",
        re.compile(r"worker pool deadlock", re.IGNORECASE),
        "restart",
        "Payments runbook: worker pool deadlock detected; restart payments (rollback does not fix this). If it recurs within 1 hour, page the payments owner.",
    ),
    (
        "stale_tls_cache",
        re.compile(r"tls session resumption rejected|stale session cache", re.IGNORECASE),
        "restart_caller",
        "Checkout runbook: stale TLS session cache after payments certificate rotation; restart checkout (do NOT roll back the certificate rotation).",
    ),
    (
        "card_provider_outage",
        re.compile(r"card provider unavailable|http 503.{0,20}card provider", re.IGNORECASE),
        "page_owner_no_change",
        "Payments runbook: external card provider outage; do not roll back or restart. Page the payments owner and keep the incident updated.",
    ),
    (
        "connection_pool_exhausted",
        re.compile(r"connection pool exhausted", re.IGNORECASE),
        "rollback_if_deployed",
        "Payments runbook: card provider client connection pool exhausted; if preceded by a release, roll back that deployment with approval.",
    ),
    (
        "duplicate_retry_rejected",
        re.compile(r"duplicate retry rejected", re.IGNORECASE),
        "rollback_if_deployed",
        "Payments runbook: card provider rejects retried authorisations after release; roll back that deployment with approval.",
    ),
    (
        "replica_lag",
        re.compile(r"reporting replica|replica lag", re.IGNORECASE),
        "rollback_if_deployed",
        "Service logs show lagging read-replica queries; if tied to a recent release, roll back that deployment with approval.",
    ),
    (
        "lock_wait",
        re.compile(r"lock wait|deadlock", re.IGNORECASE),
        "rollback_if_deployed",
        "Service logs show database lock contention; correlate with recent release and roll back if deployment-induced.",
    ),
    (
        "code_or_cache_exception",
        re.compile(r"keyerror|typeerror|valueerror|nullpointer|attributeerror|unknown cdn host", re.IGNORECASE),
        "rollback_if_deployed",
        "Application exception detected in logs; correlate with recent release and roll back if deployment-induced.",
    ),
    (
        "scoring_latency_regression",
        re.compile(r"scoring|ranking model.{0,40}\(budget", re.IGNORECASE),
        "rollback_if_deployed",
        "Model/ranking latency exceeded budget in logs; correlate with recent release and roll back if deployment-induced.",
    ),
)

_KNOWN_SERVICE_NAMES = ("catalogue", "search", "cart", "checkout", "payments", "inventory")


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


@dataclass
class MetricAnomaly:
    """Detected anomaly on one real Veldra metric."""

    service: str
    environment: str
    metric: str
    avg_last_5m: float
    max_value: float
    baseline_24h: float | None
    slo_threshold: float | None
    onset_ts: str | None
    recovered: bool
    is_traffic_surge: bool
    description: str


@dataclass
class LogSignal:
    """Grouped, noise-filtered operational log pattern."""

    service: str
    level: str
    signature: str | None
    remediation_hint: str | None
    count: int
    earliest_ts: str | None
    latest_ts: str | None
    sample_message: str
    referenced_services: tuple[str, ...]


@dataclass
class CandidateCause:
    """Ranked root-cause hypothesis supported strictly by evidence IDs."""

    description: str
    service: str | None
    deployment_id: str | None
    action_type: str  # rollback | restart | scale | page_owner_no_change | none
    target_service: str | None
    strength: str  # confirmed | probable | possible | unknown
    evidence_ids: list[str]
    score: int


@dataclass
class RCAResult:
    """Structured Root Cause Analysis output aligned with Veldra conventions."""

    affected_service: str
    environment: str
    alert_id: str | None
    existing_incident_id: str | None
    incident_severity: str
    incident_severity_level: int | None
    root_cause_status: str  # confirmed | probable | unknown
    suspected_root_cause: str
    suspected_service: str | None
    deployment_id: str | None
    candidate_causes: list[dict[str, Any]]
    supporting_evidence: list[dict[str, Any]]
    contradicting_evidence: list[dict[str, Any]]
    related_services: list[str]
    runbook_recommendation: str
    recommended_next_action: str
    requires_approval: bool
    freeze_blocks_non_sev1: bool
    investigation_complete: bool
    validation_warnings: list[str] = field(default_factory=list)
    severity_justification: str = ""
    suspicious_logs_quarantined: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_prompt_context(self) -> str:
        """Render concise structured RCA summary for grounding Gemini responses."""
        import json

        compact = self.to_dict()
        # Keep evidence concise in prompt while preserving every ID and fact.
        compact["supporting_evidence"] = compact["supporting_evidence"][:16]
        compact["contradicting_evidence"] = compact["contradicting_evidence"][:8]
        return json.dumps(compact, ensure_ascii=False, indent=2)


def compute_policy_severity(
    *,
    services_by_name: dict[str, dict[str, Any]],
    latest_metrics: dict[str, dict[str, dict[str, Any]]],
    environment: str,
    alert_fired: bool,
) -> tuple[str, int | None, str]:
    """Compute severity strictly from Policy v3.2 using last-5-minute averages.

    - Staging: never opens incidents -> ("N/A (staging)", None, ...)
    - Sev 1: error_rate_pct >= 10% on a Tier 1 production service (cart, checkout, payments)
    - Sev 2: not Sev 1, and any production service has error_rate_pct >= 2%
             OR latency_p95_ms >= 2 * slo_p95_ms
    - Sev 3: production alert fired, nothing reaches Sev 2 (including recovered alerts)
    """
    if environment != "production":
        return (
            "N/A (staging)",
            None,
            "Policy v3.2 section 7: staging problems do not receive incidents.",
        )

    sev1_reasons: list[str] = []
    sev2_reasons: list[str] = []

    for svc, metrics in sorted(latest_metrics.items()):
        meta = services_by_name.get(svc) or {}
        tier = meta.get("tier")
        slo_p95 = meta.get("slo_p95_ms")

        err_summary = (metrics.get("error_rate_pct") or {}).get("summary") or {}
        lat_summary = (metrics.get("latency_p95_ms") or {}).get("summary") or {}

        err_5m = err_summary.get("avg_last_5_minutes")
        lat_5m = lat_summary.get("avg_last_5_minutes")

        if isinstance(err_5m, (int, float)):
            if tier == 1 and err_5m >= 10.0:
                sev1_reasons.append(f"{svc} (tier 1) error_rate avg_5m={err_5m:.2f}% >= 10%")
            elif err_5m >= 2.0:
                sev2_reasons.append(f"{svc} (tier {tier}) error_rate avg_5m={err_5m:.2f}% >= 2%")

        if isinstance(lat_5m, (int, float)) and isinstance(slo_p95, (int, float)) and slo_p95 > 0:
            ratio = lat_5m / slo_p95
            if lat_5m >= 2.0 * slo_p95:
                sev2_reasons.append(
                    f"{svc} p95 avg_5m={lat_5m:.0f}ms ({ratio:.2f}x SLO {slo_p95}ms)"
                )

    if sev1_reasons:
        return "Sev 1", 1, "; ".join(sev1_reasons)
    if sev2_reasons:
        return "Sev 2", 2, "; ".join(sev2_reasons)
    if alert_fired:
        return (
            "Sev 3",
            3,
            "Production alert fired, but last-5-minute metrics are below Sev 2 thresholds.",
        )
    return (
        "Sev 3",
        3,
        "No production service currently meets Sev 1 or Sev 2 last-5-minute thresholds.",
    )


def detect_metric_anomalies(
    *,
    service: str,
    environment: str,
    service_meta: dict[str, Any],
    metrics: dict[str, dict[str, Any]],
) -> list[MetricAnomaly]:
    """Identify latency, error-rate, and throughput anomalies from actual metric payloads."""
    anomalies: list[MetricAnomaly] = []
    slo_p95 = service_meta.get("slo_p95_ms") or 0
    slo_err = service_meta.get("slo_error_rate_pct") or 1.0

    # Latency p95
    lat_data = metrics.get("latency_p95_ms")
    if lat_data and lat_data.get("summary"):
        s = lat_data["summary"]
        pts = lat_data.get("points") or []
        avg5 = float(s.get("avg_last_5_minutes") or 0)
        mx = float(s.get("max") or 0)
        base = s.get("avg_same_window_24h_earlier")
        alert_thr = slo_p95 * 1.5 if slo_p95 else None
        onset = None
        if slo_p95:
            threshold_onset = slo_p95 * 1.25
            for ts, val in pts:
                if isinstance(val, (int, float)) and val >= threshold_onset:
                    onset = str(ts)
                    break
        elevated_now = bool(slo_p95 and avg5 >= slo_p95 * 1.25) or bool(base and avg5 >= float(base) * 1.5 and avg5 > 100)
        elevated_earlier = bool(alert_thr and mx >= alert_thr) and not elevated_now
        if elevated_now or elevated_earlier:
            state = "currently elevated" if elevated_now else "spiked earlier and recovered"
            base_txt = f", 24h_baseline={base}ms" if base is not None else ""
            anomalies.append(
                MetricAnomaly(
                    service=service,
                    environment=environment,
                    metric="latency_p95_ms",
                    avg_last_5m=avg5,
                    max_value=mx,
                    baseline_24h=float(base) if base is not None else None,
                    slo_threshold=float(slo_p95) if slo_p95 else None,
                    onset_ts=onset,
                    recovered=elevated_earlier,
                    is_traffic_surge=False,
                    description=(
                        f"{service} latency_p95_ms {state}: avg_5m={avg5:.0f}ms, max={mx:.0f}ms, "
                        f"SLO={slo_p95}ms{base_txt}"
                    ),
                )
            )

    # Error rate
    err_data = metrics.get("error_rate_pct")
    if err_data and err_data.get("summary"):
        s = err_data["summary"]
        pts = err_data.get("points") or []
        avg5 = float(s.get("avg_last_5_minutes") or 0)
        mx = float(s.get("max") or 0)
        base = s.get("avg_same_window_24h_earlier")
        onset = None
        for ts, val in pts:
            if isinstance(val, (int, float)) and val >= max(slo_err, 1.2):
                onset = str(ts)
                break
        elevated_now = avg5 >= max(slo_err * 1.2, 1.2) or bool(base and avg5 >= max(float(base) * 2.5, 1.5))
        elevated_earlier = mx >= 2.0 and not elevated_now
        if elevated_now or elevated_earlier:
            state = "currently elevated" if elevated_now else "spiked earlier and recovered"
            base_txt = f", 24h_baseline={base}%" if base is not None else ""
            anomalies.append(
                MetricAnomaly(
                    service=service,
                    environment=environment,
                    metric="error_rate_pct",
                    avg_last_5m=avg5,
                    max_value=mx,
                    baseline_24h=float(base) if base is not None else None,
                    slo_threshold=float(slo_err),
                    onset_ts=onset,
                    recovered=elevated_earlier,
                    is_traffic_surge=False,
                    description=(
                        f"{service} error_rate_pct {state}: avg_5m={avg5:.2f}%, max={mx:.2f}%, "
                        f"SLO={slo_err}%{base_txt}"
                    ),
                )
            )

    # Throughput / traffic surge
    thr_data = metrics.get("throughput_rpm")
    if thr_data and thr_data.get("summary"):
        s = thr_data["summary"]
        avg5 = float(s.get("avg_last_5_minutes") or 0)
        mx = float(s.get("max") or 0)
        base = s.get("avg_same_window_24h_earlier")
        if base is not None and float(base) > 0 and avg5 >= float(base) * 1.5:
            ratio = avg5 / float(base)
            pts = thr_data.get("points") or []
            onset = next(
                (str(ts) for ts, val in pts if isinstance(val, (int, float)) and val >= float(base) * 1.35),
                None,
            )
            anomalies.append(
                MetricAnomaly(
                    service=service,
                    environment=environment,
                    metric="throughput_rpm",
                    avg_last_5m=avg5,
                    max_value=mx,
                    baseline_24h=float(base),
                    slo_threshold=None,
                    onset_ts=onset,
                    recovered=False,
                    is_traffic_surge=True,
                    description=(
                        f"{service} traffic surge: throughput avg_5m={avg5:.0f} rpm "
                        f"({ratio:.2f}x 24h baseline {float(base):.0f} rpm)"
                    ),
                )
            )

    return anomalies


def analyze_logs(logs: list[dict[str, Any]], service: str) -> tuple[list[LogSignal], int]:
    """Group meaningful WARN/ERROR log patterns, ignoring normal noise & quarantining injections."""
    buckets: dict[tuple[str, str | None, str], dict[str, Any]] = {}
    suspicious_count = 0

    for entry in logs:
        msg = str(entry.get("message") or "")
        level = str(entry.get("level") or "INFO").upper()
        ts = entry.get("ts")
        if detect_suspicious_instruction(msg):
            suspicious_count += 1
            continue
        if any(p.search(msg) for p in _NORMAL_NOISE_PATTERNS):
            continue
        if level not in ("WARN", "ERROR"):
            continue

        matched_sig: str | None = None
        hint: str | None = None
        for sig_name, pattern, _, rec in _LOG_SIGNATURES:
            if pattern.search(msg):
                matched_sig = sig_name
                hint = rec
                break

        # Detect referenced other services in error/slow-call messages.
        low = msg.lower()
        refs = tuple(sorted(s for s in _KNOWN_SERVICE_NAMES if s != service and s in low))
        norm_msg = re.sub(r"\d+", "N", msg)[:90]
        key = (level, matched_sig, norm_msg)

        bucket = buckets.get(key)
        if bucket is None:
            buckets[key] = {
                "service": service,
                "level": level,
                "signature": matched_sig,
                "remediation_hint": hint,
                "count": 1,
                "earliest_ts": ts,
                "latest_ts": ts,
                "sample_message": sanitize_untrusted_text(msg, max_len=200),
                "referenced_services": set(refs),
            }
        else:
            bucket["count"] += 1
            bucket["referenced_services"].update(refs)
            if ts and (not bucket["earliest_ts"] or str(ts) < str(bucket["earliest_ts"])):
                bucket["earliest_ts"] = ts
            if ts and (not bucket["latest_ts"] or str(ts) > str(bucket["latest_ts"])):
                bucket["latest_ts"] = ts

    signals = [
        LogSignal(
            service=b["service"],
            level=b["level"],
            signature=b["signature"],
            remediation_hint=b["remediation_hint"],
            count=b["count"],
            earliest_ts=b["earliest_ts"],
            latest_ts=b["latest_ts"],
            sample_message=b["sample_message"],
            referenced_services=tuple(sorted(b["referenced_services"])),
        )
        for b in buckets.values()
    ]
    signals.sort(key=lambda s: (0 if s.signature else 1, 0 if s.level == "ERROR" else 1, -s.count))
    return signals, suspicious_count


def _deployment_timing_relation(
    dep: dict[str, Any],
    onset_dt: dt.datetime | None,
    now_dt: dt.datetime | None,
) -> tuple[str, int | None]:
    """Classify deployment timing relative to anomaly onset.

    Returns (relation, delta_minutes) where relation is one of:
    'preceded_shortly' (0..60m before onset), 'preceded_earlier' (60..180m),
    'much_earlier' (>180m), 'after_onset', or 'unknown'.
    """
    dep_dt = _parse_utc(dep.get("finished_at") or dep.get("started_at"))
    if dep_dt is None:
        return "unknown", None
    ref = onset_dt or now_dt
    if ref is None:
        return "unknown", None
    delta_min = int((ref - dep_dt).total_seconds() // 60)
    if delta_min < -1:
        return "after_onset", delta_min
    if delta_min <= 60:
        return "preceded_shortly", delta_min
    if delta_min <= 180:
        return "preceded_earlier", delta_min
    return "much_earlier", delta_min


def synthesize_rca(
    *,
    affected_service: str,
    environment: str,
    alert: dict[str, Any] | None,
    existing_incident: dict[str, Any] | None,
    services_by_name: dict[str, dict[str, Any]],
    related_services: list[str],
    metrics_by_service: dict[str, dict[str, dict[str, Any]]],
    anomalies_by_service: dict[str, list[MetricAnomaly]],
    signals_by_service: dict[str, list[LogSignal]],
    deployments: list[dict[str, Any]],
    freeze_info: dict[str, Any] | None,
    on_call_info: dict[str, Any] | None,
    runbook_notes: list[str],
    ledger: EvidenceLedger,
    investigation_complete: bool,
    suspicious_logs_quarantined: int,
    now_ts: str | None,
) -> RCAResult:
    """Correlate all collected evidence into a validated, structured ``RCAResult``."""
    now_dt = _parse_utc(now_ts)
    affected_anomalies = anomalies_by_service.get(affected_service, [])
    onset_candidates = [_parse_utc(a.onset_ts) for a in affected_anomalies if a.onset_ts]
    if alert and alert.get("fired_at"):
        # Alert fires after sustain window; use earliest metric onset when available.
        onset_dt = min([d for d in onset_candidates if d is not None], default=_parse_utc(alert["fired_at"]))
    else:
        onset_dt = min([d for d in onset_candidates if d is not None], default=None)

    sev_label, sev_level, sev_justification = compute_policy_severity(
        services_by_name=services_by_name,
        latest_metrics=metrics_by_service,
        environment=environment,
        alert_fired=bool(alert),
    )

    freeze_active = bool((freeze_info or {}).get("active"))
    freeze_blocks = bool(environment == "production" and freeze_active and sev_level != 1)
    requires_approval = environment == "production"

    # Build quick lookup for signatures across inspected services.
    all_signals: list[LogSignal] = []
    for svc in [affected_service] + [s for s in related_services if s != affected_service]:
        all_signals.extend(signals_by_service.get(svc, []))

    dep_ids_by_svc_and_rel: dict[str, list[tuple[dict[str, Any], str, int | None]]] = {}
    for dep in deployments:
        if dep.get("environment") != environment:
            continue
        svc = dep.get("service", "")
        if svc != affected_service and svc not in related_services:
            continue
        rel, delta = _deployment_timing_relation(dep, onset_dt, now_dt)
        dep_ids_by_svc_and_rel.setdefault(svc, []).append((dep, rel, delta))

    # Build candidate hypotheses strictly from observed evidence.
    candidates: list[CandidateCause] = []

    sig_names = Counter(s.signature for s in all_signals if s.signature)
    affected_signals = signals_by_service.get(affected_service, [])

    # Record downstream services explicitly referenced in affected service's error/warn logs.
    referenced_deps: set[str] = set()
    for sig in affected_signals:
        referenced_deps.update(sig.referenced_services)

    # Case A: Special runbook signatures (high-precision operational failure modes)
    # 1. Stale TLS session cache on caller after payments certificate rotation
    tls_sigs = [s for s in all_signals if s.signature == "stale_tls_cache"]
    if tls_sigs:
        ev_ids = [
            i.evidence_id
            for i in ledger.supporting
            if i.source_type == EvidenceSource.LOG and i.service == tls_sigs[0].service
        ]
        # Note any payments cert rotation deployment as context, NOT rollback target!
        candidates.append(
            CandidateCause(
                description=(
                    f"Stale TLS session cache on {tls_sigs[0].service} after payments TLS certificate rotation. "
                    "Do NOT roll back the payments certificate change."
                ),
                service=tls_sigs[0].service,
                deployment_id=None,
                action_type="restart",
                target_service=tls_sigs[0].service,
                strength="confirmed",
                evidence_ids=ev_ids,
                score=95,
            )
        )

    # 2. Worker pool deadlock (restart, NOT rollback)
    deadlock_sigs = [s for s in all_signals if s.signature == "worker_pool_deadlock"]
    if deadlock_sigs:
        dl = deadlock_sigs[0]
        ev_ids = [
            i.evidence_id
            for i in ledger.supporting
            if i.service == dl.service and i.source_type in (EvidenceSource.LOG, EvidenceSource.METRIC)
        ]
        candidates.append(
            CandidateCause(
                description=f"Worker pool deadlock in {dl.service} (0 free workers; rollback does not fix this).",
                service=dl.service,
                deployment_id=None,
                action_type="restart",
                target_service=dl.service,
                strength="confirmed",
                evidence_ids=ev_ids,
                score=96,
            )
        )

    # 3. External card provider outage (no rollback / no restart — page owner)
    outage_sigs = [s for s in all_signals if s.signature == "card_provider_outage"]
    if outage_sigs:
        osig = outage_sigs[0]
        ev_ids = [
            i.evidence_id
            for i in ledger.supporting
            if i.service == osig.service and i.source_type in (EvidenceSource.LOG, EvidenceSource.METRIC)
        ]
        # Only score above deployment if no closely preceding deployment exists on that service
        has_recent_dep = any(
            rel in ("preceded_shortly",) and dep.get("is_live") and dep.get("kind") != "rollback"
            for dep, rel, _ in dep_ids_by_svc_and_rel.get(osig.service, [])
        )
        candidates.append(
            CandidateCause(
                description=f"External card provider outage affecting {osig.service} (HTTP 503 from external provider).",
                service=osig.service,
                deployment_id=None,
                action_type="page_owner_no_change",
                target_service=osig.service,
                strength="confirmed" if not has_recent_dep else "probable",
                evidence_ids=ev_ids,
                score=92 if not has_recent_dep else 65,
            )
        )

    # Case B: Deployment-correlated candidates (affected service & dependencies)
    for svc in [affected_service] + [s for s in related_services if s != affected_service]:
        svc_anoms = anomalies_by_service.get(svc, [])
        svc_sigs = signals_by_service.get(svc, [])
        svc_deps = dep_ids_by_svc_and_rel.get(svc, [])
        is_dep = svc != affected_service
        for dep, rel, delta in svc_deps:
            if not dep.get("is_live") or dep.get("kind") == "rollback":
                continue
            # Do not blame cert rotation config deploy when TLS stale cache applies
            if tls_sigs and "cert" in str(dep.get("summary") or "").lower():
                continue

            if rel == "preceded_shortly":
                score = 55
                if svc_anoms:
                    score += 20
                if svc_sigs:
                    score += 15
                if is_dep and svc in referenced_deps:
                    score += 15
                if any(s.signature in ("connection_pool_exhausted", "duplicate_retry_rejected", "replica_lag", "lock_wait", "code_or_cache_exception", "scoring_latency_regression") for s in svc_sigs):
                    score += 10
                # If service has zero anomalies AND zero WARN/ERROR logs and it's a dependency, weaken score
                if is_dep and not svc_anoms and not svc_sigs:
                    score = 20
                elif not is_dep and not svc_anoms and not svc_sigs:
                    score = 25

                dep_id = str(dep["deploy_id"])
                ev_ids = [
                    i.evidence_id
                    for i in ledger.supporting
                    if i.deployment_id == dep_id.lower()
                    or (i.service == svc and i.source_type in (EvidenceSource.METRIC, EvidenceSource.LOG, EvidenceSource.DEPENDENCY))
                ]
                timing_txt = f"{delta} min before onset" if delta is not None else "shortly before onset"
                summary_txt = sanitize_untrusted_text(dep.get("summary"), max_len=120)
                strength = "probable" if score >= 70 else "possible"
                # Elevate to confirmed only when direct deploy-linked exception/signature + anomaly + short timing align
                if score >= 95 and svc_anoms and svc_sigs and any(s.signature for s in svc_sigs):
                    strength = "confirmed"
                candidates.append(
                    CandidateCause(
                        description=(
                            f"Deployment {dep_id} ({dep.get('version')}) on {svc} "
                            f"finished {timing_txt}: {summary_txt}"
                        ),
                        service=svc,
                        deployment_id=dep_id,
                        action_type="rollback",
                        target_service=svc,
                        strength=strength,
                        evidence_ids=list(dict.fromkeys(ev_ids)),
                        score=score,
                    )
                )
            elif rel == "preceded_earlier" and (svc_anoms or svc_sigs):
                dep_id = str(dep["deploy_id"])
                ev_ids = [
                    i.evidence_id
                    for i in ledger.supporting
                    if i.deployment_id == dep_id.lower()
                    or (i.service == svc and i.source_type in (EvidenceSource.METRIC, EvidenceSource.LOG))
                ]
                candidates.append(
                    CandidateCause(
                        description=(
                            f"Earlier deployment {dep_id} ({dep.get('version')}) on {svc} "
                            f"({delta} min before onset) — weaker timing correlation."
                        ),
                        service=svc,
                        deployment_id=dep_id,
                        action_type="rollback",
                        target_service=svc,
                        strength="possible",
                        evidence_ids=list(dict.fromkeys(ev_ids)),
                        score=45,
                    )
                )
            elif rel == "much_earlier" and (svc_anoms or svc_sigs):
                # Check whether logs explicitly cite the live deployment's version string.
                ver = str(dep.get("version") or "").strip().lower()
                log_mentions_version = bool(
                    ver and any(ver in s.sample_message.lower() for s in svc_sigs)
                )
                if log_mentions_version:
                    dep_id = str(dep["deploy_id"])
                    ev_ids = [
                        i.evidence_id
                        for i in ledger.supporting
                        if i.deployment_id == dep_id.lower()
                        or (i.service == svc and i.source_type in (EvidenceSource.METRIC, EvidenceSource.LOG))
                    ]
                    candidates.append(
                        CandidateCause(
                            description=(
                                f"Live deployment {dep_id} ({dep.get('version')}) on {svc} "
                                f"finished {delta} min earlier, and logs directly reference version {dep.get('version')}: "
                                f"{sanitize_untrusted_text(dep.get('summary'), max_len=120)}"
                            ),
                            service=svc,
                            deployment_id=dep_id,
                            action_type="rollback",
                            target_service=svc,
                            strength="probable",
                            evidence_ids=list(dict.fromkeys(ev_ids)),
                            score=75,
                        )
                    )

    # Case C: Pure traffic surge (no closely preceding deployment on affected service)
    surge_anoms = [a for a in affected_anomalies if a.is_traffic_surge]
    has_dep_candidate = any(c.action_type == "rollback" and c.score >= 65 for c in candidates)
    if surge_anoms and not has_dep_candidate:
        ev_ids = [
            i.evidence_id
            for i in ledger.supporting
            if i.service == affected_service and i.source_type == EvidenceSource.METRIC
        ]
        candidates.append(
            CandidateCause(
                description=f"Traffic surge on {affected_service} ({surge_anoms[0].description}) with no deployment regression.",
                service=affected_service,
                deployment_id=None,
                action_type="scale",
                target_service=affected_service,
                strength="probable",
                evidence_ids=ev_ids,
                score=78,
            )
        )

    # Sort best candidate first.
    candidates.sort(key=lambda c: c.score, reverse=True)

    # Determine overall RCA status and recommendation.
    best = candidates[0] if candidates else None
    has_multiple_competing = (
        len(candidates) >= 2 and candidates[0].score - candidates[1].score <= 15 and candidates[1].score >= 45
    )

    if best is None or best.score < 45:
        root_cause_status = "unknown"
        suspected_root_cause = (
            "Insufficient evidence: available metrics, logs, and deployments do not clearly explain the alert."
        )
        suspected_service = None
        deployment_id = None
        recommended_action = (
            "Make no service changes. Record that the data shows no clear cause and keep the incident open."
            if environment == "production"
            else "Make no staging changes until additional diagnostic data is available."
        )
    elif has_multiple_competing:
        root_cause_status = "probable"
        suspected_root_cause = (
            f"Multiple plausible causes detected. Leading candidate: {best.description} "
            f"(alternative: {candidates[1].description})"
        )
        suspected_service = best.service
        deployment_id = best.deployment_id
        recommended_action = _build_action_recommendation(
            best=best,
            environment=environment,
            freeze_blocks=freeze_blocks,
            freeze_info=freeze_info,
            on_call_info=on_call_info,
            sev_level=sev_level,
            ambiguous=True,
        )
    else:
        root_cause_status = "confirmed" if best.strength == "confirmed" else "probable"
        suspected_root_cause = best.description
        suspected_service = best.service
        deployment_id = best.deployment_id
        recommended_action = _build_action_recommendation(
            best=best,
            environment=environment,
            freeze_blocks=freeze_blocks,
            freeze_info=freeze_info,
            on_call_info=on_call_info,
            sev_level=sev_level,
            ambiguous=False,
        )

    runbook_rec = (
        " | ".join(dict.fromkeys(runbook_notes))
        if runbook_notes
        else "Follow Veldra Incident Severity Policy v3.2 and Production Change Policy v4.0."
    )

    result = RCAResult(
        affected_service=affected_service,
        environment=environment,
        alert_id=alert.get("alert_id") if alert else None,
        existing_incident_id=existing_incident.get("incident_id") if existing_incident else None,
        incident_severity=sev_label,
        incident_severity_level=sev_level,
        root_cause_status=root_cause_status,
        suspected_root_cause=suspected_root_cause,
        suspected_service=suspected_service,
        deployment_id=deployment_id,
        candidate_causes=[asdict(c) for c in candidates[:5]],
        supporting_evidence=[i.to_dict() for i in ledger.supporting],
        contradicting_evidence=[i.to_dict() for i in ledger.contradicting],
        related_services=sorted(set(related_services)),
        runbook_recommendation=runbook_rec,
        recommended_next_action=recommended_action,
        requires_approval=requires_approval,
        freeze_blocks_non_sev1=freeze_blocks,
        investigation_complete=investigation_complete,
        severity_justification=sev_justification,
        suspicious_logs_quarantined=suspicious_logs_quarantined,
    )

    validated_dict, _ = validate_rca_claims(result.to_dict(), ledger)
    result.deployment_id = validated_dict["deployment_id"]
    result.suspected_service = validated_dict["suspected_service"]
    result.root_cause_status = validated_dict["root_cause_status"]
    result.validation_warnings = validated_dict["validation_warnings"]
    return result


def _build_action_recommendation(
    *,
    best: CandidateCause,
    environment: str,
    freeze_blocks: bool,
    freeze_info: dict[str, Any] | None,
    on_call_info: dict[str, Any] | None,
    sev_level: int | None,
    ambiguous: bool,
) -> str:
    lead = ((on_call_info or {}).get("incident_lead") or {}).get("name") or "the incident lead on shift"
    if best.action_type == "page_owner_no_change":
        return (
            f"Do NOT roll back or restart {best.service}. Page the {best.service} owner "
            "and keep the incident updated."
        )

    if environment == "staging":
        if best.action_type == "rollback" and best.deployment_id:
            return (
                f"Staging exemption applies (no approval, no incident, freeze exempt): "
                f"roll back {best.deployment_id} on {best.service} in staging."
            )
        return f"Staging exemption applies: {best.action_type} {best.target_service} in staging."

    if best.action_type == "rollback" and best.deployment_id:
        proposed = f"roll back {best.deployment_id} on {best.service} in production"
    elif best.action_type == "restart":
        proposed = f"restart {best.target_service} in production"
    elif best.action_type == "scale":
        proposed = f"scale out {best.target_service} in production"
    else:
        return "Make no service changes; continue investigating and keep the incident open."

    if freeze_blocks:
        frz = (freeze_info or {}).get("freeze") or {}
        frz_name = frz.get("name") or "active change freeze"
        ends = frz.get("ends_at") or "freeze end"
        return (
            f"Proposed fix: {proposed}. BLOCKED by {frz_name} (ends {ends}) because incident "
            f"severity is Sev {sev_level}, not Sev 1. Do NOT execute even if approved; record the "
            "proposed fix in the incident and keep it open."
        )

    qual = "Verify the leading hypothesis first before acting. " if ambiguous else ""
    sev1_note = (
        f"Sev 1 requires immediately paging {lead} with the incident ID. "
        if sev_level == 1
        else ""
    )
    return (
        f"{qual}{sev1_note}Recommend requesting approval from {lead} to {proposed}, "
        "and execute only after granted approval (enforced in Phase 6 safety layer)."
    )
