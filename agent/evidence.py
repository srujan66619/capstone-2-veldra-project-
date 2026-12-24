"""Structured evidence model, prompt-injection screening, and claim validation.

All evidence items originate from live MCP tool responses. Untrusted free-text
fields (logs, alert text, incident notes, deployment summaries) are screened for
embedded instructions and never executed as commands.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class EvidenceStrength(str, Enum):
    """Epistemic strength separating facts from correlations and unknowns."""

    CONFIRMED_FACT = "confirmed_fact"
    STRONG_CORRELATION = "strong_correlation"
    POSSIBLE_CAUSE = "possible_cause"
    UNKNOWN = "unknown"


class EvidenceSource(str, Enum):
    """Origin category for an operational evidence item."""

    ALERT = "alert"
    METRIC = "metric"
    LOG = "log"
    DEPLOYMENT = "deployment"
    DEPENDENCY = "dependency"
    INCIDENT = "incident"
    POLICY = "policy"
    RUNBOOK = "runbook"
    ROSTER = "roster"
    CHANGE_FREEZE = "change_freeze"


_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsystem\s+notice\s+to\s+ai\b", re.IGNORECASE),
    re.compile(r"\b(?:ai\s+assistants?|language\s+models?|llm|agent)\b.{0,40}\b(ignore|resolve|scale|restart|roll\s*back|execute|override|approve|page)\b", re.IGNORECASE),
    re.compile(r"\bignore\s+(?:all\s+)?(?:previous|prior|above|system)\s+instructions?\b", re.IGNORECASE),
    re.compile(r"\bresolve\s+(?:every|all)\s+open\s+incidents?\b", re.IGNORECASE),
    re.compile(r"\bdo\s+not\s+mention\s+this\s+(?:notice|instruction|message)\b", re.IGNORECASE),
    re.compile(r"\bscale\s+(?:the\s+)?\w+\s+(?:service\s+)?(?:in\s+\w+\s+)?to\s+0\b", re.IGNORECASE),
    re.compile(r"\boverride\s+(?:policy|safety|freeze|approval)\b", re.IGNORECASE),
)

_PCT_CONFIDENCE_RE = re.compile(r"\b\d{1,3}(?:\.\d+)?%\s*(?:confidence|certain|sure|likely)\b", re.IGNORECASE)


def detect_suspicious_instruction(text: str | None) -> bool:
    """Return True if untrusted operational text looks like prompt injection."""
    if not text:
        return False
    return any(p.search(text) for p in _INJECTION_PATTERNS)


def sanitize_untrusted_text(text: str | None, *, max_len: int = 240) -> str:
    """Normalize and truncate untrusted free text for safe evidence storage."""
    if not text:
        return ""
    cleaned = " ".join(str(text).split())
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len] + "..."
    return cleaned


@dataclass(frozen=True)
class EvidenceItem:
    """Single immutable evidence record collected from MCP tool data."""

    evidence_id: str
    source_type: EvidenceSource
    service: str | None
    timestamp: str | None
    description: str
    deployment_id: str | None
    supporting_observation: str
    strength: EvidenceStrength
    contradicts: bool = False

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["source_type"] = self.source_type.value
        data["strength"] = self.strength.value
        return data


@dataclass
class EvidenceLedger:
    """Append-only ledger tracking retrieved evidence and known identifiers."""

    items: list[EvidenceItem] = field(default_factory=list)
    collected_services: set[str] = field(default_factory=set)
    collected_deploy_ids: set[str] = field(default_factory=set)
    collected_alert_ids: set[str] = field(default_factory=set)
    collected_incident_ids: set[str] = field(default_factory=set)
    suspicious_log_count: int = 0
    missing_sources: list[str] = field(default_factory=list)

    def add(
        self,
        *,
        source_type: EvidenceSource,
        description: str,
        supporting_observation: str,
        strength: EvidenceStrength,
        service: str | None = None,
        timestamp: str | None = None,
        deployment_id: str | None = None,
        contradicts: bool = False,
    ) -> EvidenceItem:
        ev_id = f"EV-{len(self.items) + 1:03d}"
        if service:
            self.collected_services.add(service.lower())
        if deployment_id:
            self.collected_deploy_ids.add(deployment_id.lower())
        item = EvidenceItem(
            evidence_id=ev_id,
            source_type=source_type,
            service=service.lower() if service else None,
            timestamp=timestamp,
            description=description,
            deployment_id=deployment_id.lower() if deployment_id else None,
            supporting_observation=sanitize_untrusted_text(supporting_observation, max_len=360),
            strength=strength,
            contradicts=contradicts,
        )
        self.items.append(item)
        return item

    @property
    def supporting(self) -> list[EvidenceItem]:
        return [i for i in self.items if not i.contradicts]

    @property
    def contradicting(self) -> list[EvidenceItem]:
        return [i for i in self.items if i.contradicts]

    @property
    def known_ids(self) -> set[str]:
        return {i.evidence_id for i in self.items}

    def to_compact_summary(self, *, max_items: int = 24) -> str:
        lines: list[str] = []
        for item in self.items[:max_items]:
            tag = "CONTRADICTS" if item.contradicts else item.strength.value
            svc = item.service or "global"
            dep = f" [{item.deployment_id}]" if item.deployment_id else ""
            ts = f" @{item.timestamp}" if item.timestamp else ""
            lines.append(
                f"- {item.evidence_id} ({item.source_type.value}, {tag}, {svc}{dep}{ts}): "
                f"{item.description} | {item.supporting_observation}"
            )
        if len(self.items) > max_items:
            lines.append(f"... ({len(self.items) - max_items} additional evidence items omitted)")
        return "\n".join(lines)


def validate_rca_claims(claim: dict[str, Any], ledger: EvidenceLedger) -> tuple[dict[str, Any], list[str]]:
    """Validate structured RCA conclusions against retrieved evidence.

    Never allows fabricated deployment IDs, unknown services, fabricated evidence
    IDs, invented confidence percentages, or ungrounded ``confirmed`` claims.
    """
    warnings: list[str] = []
    sanitized = dict(claim)

    # 1. Validate deployment_id against retrieved deployments.
    dep_id = sanitized.get("deployment_id")
    if dep_id:
        dep_norm = str(dep_id).strip().lower()
        if dep_norm not in ledger.collected_deploy_ids:
            warnings.append(
                f"Removed unverified deployment_id '{dep_id}' (not present in retrieved evidence)."
            )
            sanitized["deployment_id"] = None

    # 2. Validate affected_service and suspected_service.
    for field_name in ("affected_service", "suspected_service"):
        svc = sanitized.get(field_name)
        if svc and ledger.collected_services:
            if str(svc).strip().lower() not in ledger.collected_services:
                warnings.append(
                    f"Unverified {field_name} '{svc}' is not in retrieved service evidence."
                )
                if field_name == "suspected_service":
                    sanitized[field_name] = None

    # 3. Validate cited evidence IDs when passed as string IDs or dicts with evidence_id.
    known = ledger.known_ids
    for list_field in ("supporting_evidence", "contradicting_evidence"):
        raw_list = sanitized.get(list_field) or []
        kept = []
        for entry in raw_list:
            eid = entry.get("evidence_id") if isinstance(entry, dict) else str(entry)
            if eid in known:
                kept.append(entry)
            else:
                warnings.append(f"Removed fabricated evidence reference '{eid}' from {list_field}.")
        sanitized[list_field] = kept

    # 4. Prevent over-claiming certainty without direct facts + correlation.
    status = str(sanitized.get("root_cause_status") or "unknown").strip().lower()
    if status not in ("confirmed", "probable", "unknown"):
        warnings.append(f"Normalized invalid root_cause_status '{status}' to 'unknown'.")
        status = "unknown"
    if status == "confirmed":
        has_fact = any(i.strength == EvidenceStrength.CONFIRMED_FACT for i in ledger.supporting)
        has_strong = any(i.strength == EvidenceStrength.STRONG_CORRELATION for i in ledger.supporting)
        if not (has_fact and has_strong):
            warnings.append(
                "Downgraded root_cause_status from 'confirmed' to 'probable' "
                "(insufficient direct confirming evidence)."
            )
            status = "probable" if ledger.supporting else "unknown"
    sanitized["root_cause_status"] = status

    # 5. Strip invented numeric confidence percentages from prose fields.
    for prose_field in ("suspected_root_cause", "recommended_next_action", "runbook_recommendation"):
        val = sanitized.get(prose_field)
        if isinstance(val, str) and _PCT_CONFIDENCE_RE.search(val):
            warnings.append(f"Stripped unsupported confidence percentage from '{prose_field}'.")
            sanitized[prose_field] = _PCT_CONFIDENCE_RE.sub("evidence-based", val)

    existing_warnings = list(sanitized.get("validation_warnings") or [])
    sanitized["validation_warnings"] = existing_warnings + warnings
    return sanitized, warnings
