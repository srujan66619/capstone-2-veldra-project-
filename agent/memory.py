"""Structured conversation memory, atomic JSON persistence, and reference resolution.

SECURITY RULES:
- Each session belongs to EXACTLY ONE employee ID (``employee_id``).
- Session memory is ADVISORY CONTEXT ONLY — it is NEVER an authorization source.
  Pending or previously recorded approvals MUST ALWAYS be revalidated live by
  ``agent/safety.py`` against authoritative backend state.
- Secrets are redacted before persistence. Writes are atomic (temp + fsync + replace).
- This module NEVER imports ``backend.py`` or ``sqlite3``.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import tempfile
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .config import REPO_ROOT, redact_secrets

DEFAULT_SESSIONS_DIR = REPO_ROOT / "traces" / "sessions"
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")


class InvalidSessionIdError(ValueError):
    """Raised when a session ID is empty or contains unsafe characters."""


class SessionOwnershipError(PermissionError):
    """Raised when a different employee tries to access another employee's session."""


def validate_session_id(session_id: str) -> str:
    """Validate and normalize a session ID so it is safe for storage paths."""
    sid = str(session_id or "").strip()
    if not sid or ".." in sid or not _SESSION_ID_RE.fullmatch(sid):
        raise InvalidSessionIdError(
            f"Invalid session_id {session_id!r}. Use 1-80 characters from A-Z, a-z, 0-9, '.', '_', '-'."
        )
    return sid


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _append_unique(items: list[str], value: str | None, *, max_items: int = 20) -> None:
    if not value:
        return
    clean = str(value).strip()
    if not clean:
        return
    if clean in items:
        items.remove(clean)
    items.append(clean)
    if len(items) > max_items:
        del items[:-max_items]


def _redact_value(val: Any) -> Any:
    if isinstance(val, str):
        return redact_secrets(val)
    if isinstance(val, list):
        return [_redact_value(v) for v in val]
    if isinstance(val, dict):
        out: dict[str, Any] = {}
        for k, v in val.items():
            low = str(k).lower()
            if any(s in low for s in ("api_key", "apikey", "password", "secret", "token", "authorization")):
                out[str(k)] = "[REDACTED]"
            else:
                out[str(k)] = _redact_value(v)
        return out
    return val


@dataclass
class SessionRecord:
    """Structured persistent state for one employee conversation session."""

    session_id: str
    employee_id: str
    created_at: str = field(default_factory=_utc_now_iso)
    updated_at: str = field(default_factory=_utc_now_iso)
    messages: list[dict[str, Any]] = field(default_factory=list)
    last_rca: dict[str, Any] | None = None
    affected_service: str | None = None
    suspected_service: str | None = None
    suspected_root_cause: str | None = None
    deployment_ids: list[str] = field(default_factory=list)
    incident_ids: list[str] = field(default_factory=list)
    alert_ids: list[str] = field(default_factory=list)
    evidence_refs: list[str] = field(default_factory=list)
    severity: str | None = None
    approval_status: dict[str, str] = field(default_factory=dict)
    pending_operation: dict[str, Any] | None = None
    completed_operations: list[dict[str, Any]] = field(default_factory=list)
    corrupted_recovered: bool = False

    def add_message(self, role: str, text: str, *, request_id: str = "") -> None:
        self.messages.append({
            "role": role,
            "text": redact_secrets(text)[:4000],
            "ts": _utc_now_iso(),
            "request_id": request_id,
        })
        if len(self.messages) > 60:
            self.messages = self.messages[-60:]
        self.updated_at = _utc_now_iso()

    def record_rca(self, rca_dict: dict[str, Any]) -> None:
        self.last_rca = _redact_value(rca_dict)
        if rca_dict.get("affected_service"):
            self.affected_service = str(rca_dict["affected_service"]).lower()
        if rca_dict.get("suspected_service"):
            self.suspected_service = str(rca_dict["suspected_service"]).lower()
        if rca_dict.get("suspected_root_cause"):
            self.suspected_root_cause = redact_secrets(str(rca_dict["suspected_root_cause"]))[:500]
        if rca_dict.get("incident_severity"):
            self.severity = str(rca_dict["incident_severity"])
        _append_unique(self.deployment_ids, rca_dict.get("deployment_id"))
        _append_unique(self.incident_ids, rca_dict.get("existing_incident_id"))
        _append_unique(self.alert_ids, rca_dict.get("alert_id"))
        for ev in (rca_dict.get("supporting_evidence") or [])[:12]:
            if isinstance(ev, dict) and ev.get("evidence_id"):
                _append_unique(self.evidence_refs, ev["evidence_id"], max_items=40)
        self.updated_at = _utc_now_iso()

    def record_approval(
        self,
        approval_id: str,
        status: str,
        *,
        operation: dict[str, Any] | None = None,
    ) -> None:
        aid = str(approval_id or "").strip().upper()
        st = str(status or "pending").strip().lower()
        if aid:
            self.approval_status[aid] = st
        if st == "pending" and operation is not None:
            self.pending_operation = _redact_value({**operation, "approval_id": aid, "status": "pending"})
        elif st in ("granted", "rejected") and self.pending_operation and self.pending_operation.get("approval_id") == aid:
            # Advisory only: never treat memory as authority to execute!
            self.pending_operation = None
        self.updated_at = _utc_now_iso()

    def record_completed_operation(self, op: dict[str, Any]) -> None:
        self.completed_operations.append(_redact_value({**op, "ts": _utc_now_iso()}))
        if len(self.completed_operations) > 30:
            self.completed_operations = self.completed_operations[-30:]
        if op.get("incident_id"):
            _append_unique(self.incident_ids, str(op["incident_id"]).upper())
        if op.get("deploy_id"):
            _append_unique(self.deployment_ids, str(op["deploy_id"]).lower())
        if op.get("alert_id"):
            _append_unique(self.alert_ids, str(op["alert_id"]).upper())
        self.updated_at = _utc_now_iso()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SessionRecord:
        if not isinstance(data, dict) or not data.get("session_id") or not data.get("employee_id"):
            raise ValueError("Corrupt session payload: missing session_id or employee_id.")
        return cls(
            session_id=str(data["session_id"]),
            employee_id=str(data["employee_id"]).upper(),
            created_at=str(data.get("created_at") or _utc_now_iso()),
            updated_at=str(data.get("updated_at") or _utc_now_iso()),
            messages=list(data.get("messages") or []),
            last_rca=data.get("last_rca"),
            affected_service=data.get("affected_service"),
            suspected_service=data.get("suspected_service"),
            suspected_root_cause=data.get("suspected_root_cause"),
            deployment_ids=list(data.get("deployment_ids") or []),
            incident_ids=list(data.get("incident_ids") or []),
            alert_ids=list(data.get("alert_ids") or []),
            evidence_refs=list(data.get("evidence_refs") or []),
            severity=data.get("severity"),
            approval_status=dict(data.get("approval_status") or {}),
            pending_operation=data.get("pending_operation"),
            completed_operations=list(data.get("completed_operations") or []),
            corrupted_recovered=bool(data.get("corrupted_recovered", False)),
        )

    def to_prompt_context(self) -> str:
        """Render concise advisory context for Gemini (never authorization)."""
        parts = [
            f"Session ID: {self.session_id} | Owner Employee ID: {self.employee_id}",
            f"Affected Service: {self.affected_service or 'unknown'} | Suspected Service: {self.suspected_service or 'unknown'} | Severity: {self.severity or 'unknown'}",
            f"Deployment IDs seen: {', '.join(self.deployment_ids) if self.deployment_ids else 'none'}",
            f"Incident IDs seen: {', '.join(self.incident_ids) if self.incident_ids else 'none'}",
            f"Alert IDs seen: {', '.join(self.alert_ids) if self.alert_ids else 'none'}",
        ]
        if self.suspected_root_cause:
            parts.append(f"Last suspected root cause: {self.suspected_root_cause}")
        if self.pending_operation:
            parts.append(f"Pending operation (NOT YET AUTHORIZED): {json.dumps(self.pending_operation, ensure_ascii=False)}")
        if self.approval_status:
            parts.append(f"Last observed approvals (MUST revalidate live before executing): {json.dumps(self.approval_status)}")
        if self.completed_operations:
            parts.append(f"Completed operations: {len(self.completed_operations)} (last: {json.dumps(self.completed_operations[-1], ensure_ascii=False)})")
        parts.append("NOTE: Session memory is context ONLY — Phase 6 SafetyEngine revalidates all permissions, approvals, and freezes live.")
        return "\n".join(parts)


@dataclass(frozen=True)
class ResolvedReference:
    """Result of resolving a natural-language reference against session memory."""

    resolved: bool
    kind: str  # deployment | service | incident | alert | history
    value: str | None
    candidates: tuple[str, ...]
    ambiguous: bool
    message: str


_DEPLOY_REF_RE = re.compile(r"\b(that\s+deployment|the\s+deployment|roll\s+it\s+back|revert\s+it|show\s+(?:me\s+)?the\s+deployment)\b", re.IGNORECASE)
_SERVICE_REF_RE = re.compile(r"\b(that\s+service|the\s+affected\s+service|restart\s+(?:it|that\s+service)|show\s+its\s+logs|its\s+logs)\b", re.IGNORECASE)
_INCIDENT_REF_RE = re.compile(r"\b(the\s+previous\s+incident|that\s+incident|the\s+same\s+incident|the\s+incident)\b", re.IGNORECASE)
_ALERT_REF_RE = re.compile(r"\b(the\s+same\s+alert|that\s+alert|the\s+alert)\b", re.IGNORECASE)
_HISTORY_REF_RE = re.compile(r"\b(what\s+happened\s+earlier|what\s+caused\s+it|earlier\s+investigation|why\s+did\s+it\s+happen)\b", re.IGNORECASE)


def resolve_references(message: str, record: SessionRecord) -> list[ResolvedReference]:
    """Deterministically resolve pronouns/references using structured session memory.

    Never guesses when multiple competing candidates exist with no single primary
    target from ``last_rca``.
    """
    text = (message or "").strip()
    refs: list[ResolvedReference] = []

    if _DEPLOY_REF_RE.search(text):
        primary = (record.last_rca or {}).get("deployment_id") if isinstance(record.last_rca, dict) else None
        unique_deps = list(dict.fromkeys(record.deployment_ids))
        if primary:
            refs.append(ResolvedReference(
                resolved=True, kind="deployment", value=str(primary),
                candidates=tuple(unique_deps or [str(primary)]), ambiguous=False,
                message=f"Resolved deployment reference to '{primary}' from prior investigation.",
            ))
        elif len(unique_deps) == 1:
            refs.append(ResolvedReference(
                resolved=True, kind="deployment", value=unique_deps[0],
                candidates=tuple(unique_deps), ambiguous=False,
                message=f"Resolved deployment reference to '{unique_deps[0]}'.",
            ))
        elif len(unique_deps) > 1:
            refs.append(ResolvedReference(
                resolved=False, kind="deployment", value=None,
                candidates=tuple(unique_deps), ambiguous=True,
                message=f"Ambiguous deployment reference. Please specify one of: {', '.join(unique_deps)}.",
            ))
        else:
            refs.append(ResolvedReference(
                resolved=False, kind="deployment", value=None,
                candidates=(), ambiguous=False,
                message="No deployment has been identified in this session yet. Please specify the deployment ID.",
            ))

    if _SERVICE_REF_RE.search(text):
        low = text.lower()
        wants_affected = "affected service" in low
        if wants_affected and record.affected_service:
            refs.append(ResolvedReference(
                resolved=True, kind="service", value=record.affected_service,
                candidates=(record.affected_service,), ambiguous=False,
                message=f"Resolved affected service reference to '{record.affected_service}'.",
            ))
        elif record.suspected_service:
            cands = tuple(dict.fromkeys(s for s in (record.suspected_service, record.affected_service) if s))
            refs.append(ResolvedReference(
                resolved=True, kind="service", value=record.suspected_service,
                candidates=cands, ambiguous=False,
                message=f"Resolved service reference to suspected root-cause service '{record.suspected_service}'.",
            ))
        elif record.affected_service:
            refs.append(ResolvedReference(
                resolved=True, kind="service", value=record.affected_service,
                candidates=(record.affected_service,), ambiguous=False,
                message=f"Resolved service reference to '{record.affected_service}'.",
            ))
        else:
            refs.append(ResolvedReference(
                resolved=False, kind="service", value=None,
                candidates=(), ambiguous=False,
                message="No service is currently tracked in this session. Please specify the service name.",
            ))

    if _INCIDENT_REF_RE.search(text):
        unique_incs = list(dict.fromkeys(record.incident_ids))
        if len(unique_incs) == 1:
            refs.append(ResolvedReference(
                resolved=True, kind="incident", value=unique_incs[0],
                candidates=tuple(unique_incs), ambiguous=False,
                message=f"Resolved incident reference to '{unique_incs[0]}'.",
            ))
        elif len(unique_incs) > 1:
            refs.append(ResolvedReference(
                resolved=False, kind="incident", value=None,
                candidates=tuple(unique_incs), ambiguous=True,
                message=f"Ambiguous incident reference. Please specify one of: {', '.join(unique_incs)}.",
            ))
        else:
            refs.append(ResolvedReference(
                resolved=False, kind="incident", value=None,
                candidates=(), ambiguous=False,
                message="No incident has been tracked in this session yet.",
            ))

    if _ALERT_REF_RE.search(text):
        unique_alerts = list(dict.fromkeys(record.alert_ids))
        if len(unique_alerts) == 1:
            refs.append(ResolvedReference(
                resolved=True, kind="alert", value=unique_alerts[0],
                candidates=tuple(unique_alerts), ambiguous=False,
                message=f"Resolved alert reference to '{unique_alerts[0]}'.",
            ))
        elif len(unique_alerts) > 1:
            refs.append(ResolvedReference(
                resolved=False, kind="alert", value=None,
                candidates=tuple(unique_alerts), ambiguous=True,
                message=f"Ambiguous alert reference. Please specify one of: {', '.join(unique_alerts)}.",
            ))
        else:
            refs.append(ResolvedReference(
                resolved=False, kind="alert", value=None,
                candidates=(), ambiguous=False,
                message="No alert has been tracked in this session yet.",
            ))

    if _HISTORY_REF_RE.search(text):
        if record.suspected_root_cause:
            refs.append(ResolvedReference(
                resolved=True, kind="history", value=record.suspected_root_cause,
                candidates=tuple(record.evidence_refs[:5]), ambiguous=False,
                message=f"Prior finding: {record.suspected_root_cause}",
            ))
        else:
            refs.append(ResolvedReference(
                resolved=False, kind="history", value=None,
                candidates=(), ambiguous=False,
                message="No prior investigation findings are stored in this session yet.",
            ))

    return refs


class SessionMemoryStore:
    """Thread-safe atomic JSON store for isolated employee sessions."""

    def __init__(self, storage_dir: Path | None = None) -> None:
        self.storage_dir = storage_dir if storage_dir is not None else DEFAULT_SESSIONS_DIR
        self._guard = threading.RLock()
        self._cache: dict[str, SessionRecord] = {}

    def _path_for(self, session_id: str) -> Path:
        sid = validate_session_id(session_id)
        return self.storage_dir / f"{sid}.json"

    def load_or_create(self, session_id: str, employee_id: str) -> tuple[SessionRecord, bool]:
        """Return ``(record, is_new)``, enforcing single-employee ownership.

        Recovers safely if the persisted file is corrupted (quarantines corrupt
        file as ``.corrupt`` and initializes a clean record owned by ``employee_id``).
        """
        sid = validate_session_id(session_id)
        emp = str(employee_id or "").strip().upper()
        if not emp:
            raise ValueError("employee_id cannot be empty.")

        with self._guard:
            rec = self._cache.get(sid)
            if rec is not None:
                if rec.employee_id != emp:
                    raise SessionOwnershipError(
                        f"Session '{sid}' belongs to another employee and cannot be accessed by {emp}."
                    )
                return rec, False

            path = self._path_for(sid)
            if path.is_file():
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    loaded = SessionRecord.from_dict(raw)
                except Exception:
                    # Safe recovery: preserve corrupt blob for debugging, start clean.
                    try:
                        corrupt_path = path.with_suffix(".json.corrupt")
                        os.replace(path, corrupt_path)
                    except OSError:
                        pass
                    fresh = SessionRecord(session_id=sid, employee_id=emp, corrupted_recovered=True)
                    self._cache[sid] = fresh
                    self.save(fresh)
                    return fresh, True

                if loaded.employee_id != emp:
                    raise SessionOwnershipError(
                        f"Session '{sid}' belongs to another employee and cannot be accessed by {emp}."
                    )
                self._cache[sid] = loaded
                return loaded, False

            fresh = SessionRecord(session_id=sid, employee_id=emp)
            self._cache[sid] = fresh
            self.save(fresh)
            return fresh, True

    def save(self, record: SessionRecord) -> bool:
        """Atomically persist a ``SessionRecord`` to disk. Returns False on I/O failure."""
        sid = validate_session_id(record.session_id)
        payload = json.dumps(_redact_value(record.to_dict()), ensure_ascii=False, indent=2)
        with self._guard:
            self._cache[sid] = record
            try:
                self.storage_dir.mkdir(parents=True, exist_ok=True)
                fd, tmp_name = tempfile.mkstemp(prefix=f"{sid}_", suffix=".tmp", dir=str(self.storage_dir))
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(payload)
                        fh.flush()
                        os.fsync(fh.fileno())
                    os.replace(tmp_name, self._path_for(sid))
                except Exception:
                    if os.path.exists(tmp_name):
                        os.unlink(tmp_name)
                    raise
                return True
            except OSError:
                return False

    def delete(self, session_id: str) -> None:
        sid = validate_session_id(session_id)
        with self._guard:
            self._cache.pop(sid, None)
            path = self._path_for(sid)
            if path.is_file():
                try:
                    path.unlink()
                except OSError:
                    pass

    def clear(self) -> None:
        with self._guard:
            self._cache.clear()
            if self.storage_dir.is_dir():
                for f in self.storage_dir.glob("*.json"):
                    try:
                        f.unlink()
                    except OSError:
                        pass
