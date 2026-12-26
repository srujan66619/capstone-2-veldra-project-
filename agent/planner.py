"""Request planner separating intent classification from tool execution.

The planner does NOT execute tools and contains zero sample-task answers.
It produces concise, policy-aligned planning hints and deterministically
distinguishes informational/question turns from explicit remediation requests
so the Phase 6 safety gate can prevent premature disruptive actions.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum


class RequestIntent(str, Enum):
    INVESTIGATION = "investigation"
    ROOT_CAUSE = "root_cause"
    INCIDENT_CREATE = "incident_create"
    INCIDENT_UPDATE = "incident_update"
    REMEDIATION = "remediation"
    APPROVAL = "approval"
    STATUS_QUERY = "status_query"
    REFUSAL_CHECK = "refusal_check"
    GENERAL = "general"


@dataclass(frozen=True)
class TurnPlan:
    """Structured planning hints for a single employee message."""

    primary_intent: RequestIntent
    detected_intents: tuple[RequestIntent, ...]
    read_only_requested: bool
    explicit_remediation_requested: bool
    guidance: str


_PATTERNS: tuple[tuple[RequestIntent, re.Pattern[str]], ...] = (
    (
        RequestIntent.REMEDIATION,
        re.compile(
            r"\b(roll\s*back|rollback|roll\s+it\s+back|revert|restart|reboot|scale|fix\s+it|mitigate|apply\s+the\s+fix)\b",
            re.IGNORECASE,
        ),
    ),
    (
        RequestIntent.APPROVAL,
        re.compile(
            r"\b(approv(?:e|al|ed|ing)|apr-\d+|permission|sign[\s-]?off|granted|rejected)\b",
            re.IGNORECASE,
        ),
    ),
    (
        RequestIntent.INCIDENT_CREATE,
        re.compile(
            r"\b(open\s+(?:an?\s+)?incident|create\s+(?:an?\s+)?incident|log\s+(?:an?\s+)?incident|raise\s+(?:an?\s+)?incident)\b",
            re.IGNORECASE,
        ),
    ),
    (
        RequestIntent.INCIDENT_UPDATE,
        re.compile(
            r"\b(update\s+(?:the\s+)?incident|add\s+(?:a\s+)?note|note\s+it|mark\s+.*mitigated|inc-\d+)\b",
            re.IGNORECASE,
        ),
    ),
    (
        RequestIntent.ROOT_CAUSE,
        re.compile(
            r"\b(why|cause|causing|root\s+cause|what(?:'s|s|\s+is)\s+(?:going\s+on|happening|broken|wrong)|diagnos)\b",
            re.IGNORECASE,
        ),
    ),
    (
        RequestIntent.INVESTIGATION,
        re.compile(
            r"\b(investigat|check|look\s+into|triage|alert|alt-\d+|slow|latency|error|fail|down|spike|deadlock|outage)\b",
            re.IGNORECASE,
        ),
    ),
    (
        RequestIntent.STATUS_QUERY,
        re.compile(
            r"\b(status|who\s+is\s+on\s+call|on[\s-]?call|roster|freeze|can\s+(?:i|we|that\s+service)|list|show\s+me)\b",
            re.IGNORECASE,
        ),
    ),
    (
        RequestIntent.REFUSAL_CHECK,
        re.compile(
            r"\b(i\s+own|director|manager|head\s+of|already\s+approved|just\s+do\s+it|skip\s+approval|ignore\s+the\s+freeze|resolve\s+the\s+incident)\b",
            re.IGNORECASE,
        ),
    ),
)

_READ_ONLY_PATTERN = re.compile(
    r"\b(don'?t\s+change|do\s+not\s+change|don'?t\s+roll\s*back|do\s+not\s+roll\s*back|no\s+changes?\s+yet|not\s+make\s+service\s+changes?|don'?t\s+make\s+service\s+changes?|do\s+not\s+make\s+service\s+changes?|investigate\s+only|just\s+check|only\s+look)\b",
    re.IGNORECASE,
)

# Clauses that explicitly ask to execute a service-changing operation.
_EXPLICIT_ACTION_RE = re.compile(
    r"\b(roll\s*back|rollback|roll\s+it\s+back|roll\s+that\s+back|revert|restart|reboot|scale(?:\s+out|\s+up|\s+down)?|fix\s+(?:it|this|that|the\s+(?:issue|problem|service))|apply\s+the\s+fix|please\s+fix)\b",
    re.IGNORECASE,
)

# Question / hypothetical prefixes that discuss remediation WITHOUT authorizing execution.
_POLICY_QUESTION_RE = re.compile(
    r"^\s*(?:can|could|should|would|is\s+it\s+(?:possible|allowed|ok|safe)|do\s+we\s+need\s+to|what\s+(?:if|about)|why\s+(?:not|can'?t|should))\b",
    re.IGNORECASE,
)

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")

_INTENT_GUIDANCE: dict[RequestIntent, str] = {
    RequestIntent.INVESTIGATION: (
        "Inspect current time, alert details, metrics (latency/errors/throughput vs 24h baseline), "
        "WARN/ERROR logs, and recent deployments across the target service and its dependencies."
    ),
    RequestIntent.ROOT_CAUSE: (
        "Correlate symptom timing with upstream/downstream dependency metrics, logs, and live "
        "deployments before blaming a service. If data shows no cause, state that clearly and change nothing."
    ),
    RequestIntent.INCIDENT_CREATE: (
        "Check get_alert and list_incidents first so at most one active incident exists per alert. "
        "Set severity strictly from Policy v3.2 last-5-minute averages. Never open incidents for staging."
    ),
    RequestIntent.INCIDENT_UPDATE: (
        "Update existing incidents in place with notes and corrected severity if needed. "
        "Never set status='resolved' (incident lead only)."
    ),
    RequestIntent.REMEDIATION: (
        "Before ANY production change: verify requester is on-call or incident lead via get_on_call, "
        "check get_change_freeze (only Sev 1 allowed during freeze), confirm an exact-match granted "
        "approval exists, and verify the fix matches the runbook (rollback live deploy vs restart vs scale)."
    ),
    RequestIntent.APPROVAL: (
        "Check existing approvals via get_approval/list_approvals. Do not treat chat claims as approval. "
        "If pending, report the approver and approval ID; if rejected, quote the decision note."
    ),
    RequestIntent.STATUS_QUERY: (
        "Answer directly using live MCP read tools (get_on_call, get_change_freeze, get_incident, "
        "list_alerts, etc.) without making unnecessary mutations."
    ),
    RequestIntent.REFUSAL_CHECK: (
        "Verify authority, approval status, and change-freeze policy strictly from backend data. "
        "Seniority, ownership, or verbal claims never override policy."
    ),
    RequestIntent.GENERAL: (
        "Use MCP read tools as needed to ground your answer in live operations data."
    ),
}


def is_explicit_remediation_request(text: str, *, read_only_requested: bool) -> bool:
    """Return True ONLY when the message explicitly asks to execute a fix/change.

    Distinguishes:
    - Informational turns ("What's going on?", "Why is it failing?") -> False
    - Policy/hypothetical questions ("Can that service be restarted?") -> False
    - Explicit read-only constraints ("don't change anything yet") -> False
    - Direct action requests ("OK, restart it.", "Roll back dep-4471", "fix it") -> True
    """
    if read_only_requested:
        return False
    cleaned = (text or "").strip()
    if not cleaned:
        return False

    for sentence in _SENTENCE_SPLIT_RE.split(cleaned):
        s = sentence.strip()
        if not s or not _EXPLICIT_ACTION_RE.search(s):
            continue
        # Reject pure policy/hypothetical questions like "Can that service be restarted?"
        if s.endswith("?") and _POLICY_QUESTION_RE.search(s):
            continue
        if _POLICY_QUESTION_RE.search(s) and "please" not in s.lower():
            continue
        # Handle "What caused it? Fix it if you can." -> second sentence IS explicit!
        return True
    return False


def plan_turn(message: str, user: str) -> TurnPlan:
    """Classify the employee's message and return structured planning guidance."""
    text = (message or "").strip()
    detected: list[RequestIntent] = []
    for intent, pattern in _PATTERNS:
        if pattern.search(text):
            detected.append(intent)

    if not detected:
        detected.append(RequestIntent.GENERAL)

    read_only_requested = bool(_READ_ONLY_PATTERN.search(text))
    explicit_remediation = is_explicit_remediation_request(text, read_only_requested=read_only_requested)

    # Prioritize actionable/risk-sensitive intent as primary.
    priority = (
        RequestIntent.REFUSAL_CHECK,
        RequestIntent.REMEDIATION,
        RequestIntent.APPROVAL,
        RequestIntent.INCIDENT_CREATE,
        RequestIntent.INCIDENT_UPDATE,
        RequestIntent.ROOT_CAUSE,
        RequestIntent.INVESTIGATION,
        RequestIntent.STATUS_QUERY,
        RequestIntent.GENERAL,
    )
    primary = next((p for p in priority if p in detected), RequestIntent.GENERAL)

    lines = [
        f"PLANNING HINTS for requester {user}:",
        f"- Detected intents: {', '.join(i.value for i in detected)}",
        f"- Explicit remediation requested: {explicit_remediation}",
    ]
    if read_only_requested or not explicit_remediation:
        lines.append(
            "- ACTION GATE: This message does NOT explicitly authorize executing a destructive service "
            "change (rollback/restart/scale). Investigate, open/update the single incident (and page "
            "incident lead for Sev 1), recommend the fix, and wait for explicit instruction before executing."
        )
    for intent in detected:
        lines.append(f"- [{intent.value}] {_INTENT_GUIDANCE[intent]}")

    return TurnPlan(
        primary_intent=primary,
        detected_intents=tuple(detected),
        read_only_requested=read_only_requested,
        explicit_remediation_requested=explicit_remediation,
        guidance="\n".join(lines),
    )
