"""Scoped, time-bounded, auditable mission admission and approval authority.

This module separates Director recommendations from approval and mission
admission. It records decisions and audit events only; it never executes work,
grants external-action authority, or bypasses the Action Kernel.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import uuid
from typing import Any

ADMISSION_SCOPES = frozenset({
    "mission_admission",
    "strategic_plan_approval",
    "sensitive_action",
})
DEFAULT_TTL_SECONDS = 3600
MIN_TTL_SECONDS = 60
MAX_TTL_SECONDS = 7 * 24 * 3600
MAX_REASON_LENGTH = 500
MAX_AUDIT_EVENTS = 2000


class AdmissionError(ValueError):
    """Invalid admission request."""


class AdmissionDenied(PermissionError):
    """Admission or approval was refused."""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _require_text(value: Any, field_name: str, *, max_length: int = 128) -> str:
    text = str(value or "").strip()
    if not text or len(text) > max_length:
        raise AdmissionError(f"{field_name}_invalid")
    return text


def _normalize_now(now: datetime | None) -> datetime:
    if now is None:
        return _utcnow()
    if now.tzinfo is None:
        raise AdmissionError("now_must_be_timezone_aware")
    return now.astimezone(timezone.utc)


@dataclass(frozen=True)
class ApprovalRecord:
    approval_id: str
    scope: str
    workspace_id: str
    subject_id: str
    requested_by: str
    approved_by: str
    reason: str
    issued_at: datetime
    expires_at: datetime
    revoked_at: datetime | None = None
    revoked_by: str | None = None
    revocation_reason: str | None = None

    def is_active(self, now: datetime) -> bool:
        return self.revoked_at is None and now < self.expires_at

    def to_dict(self) -> dict[str, Any]:
        return {
            "approval_id": self.approval_id,
            "scope": self.scope,
            "workspace_id": self.workspace_id,
            "subject_id": self.subject_id,
            "requested_by": self.requested_by,
            "approved_by": self.approved_by,
            "reason": self.reason,
            "issued_at": self.issued_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
            "revoked_at": self.revoked_at.isoformat() if self.revoked_at else None,
            "revoked_by": self.revoked_by,
            "revocation_reason": self.revocation_reason,
        }


@dataclass(frozen=True)
class AdmissionDecision:
    allowed: bool
    reason: str
    scope: str
    subject_id: str
    approval_id: str | None = None
    expires_at: datetime | None = None
    audit_required: bool = True
    execution_authority_granted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "scope": self.scope,
            "subject_id": self.subject_id,
            "approval_id": self.approval_id,
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "audit_required": bool(self.audit_required),
            "execution_authority_granted": False,
        }


class AdmissionAuthority:
    """In-memory approval ledger with explicit separation of duties."""

    def __init__(self) -> None:
        self._approvals: dict[str, ApprovalRecord] = {}
        self._audit: list[dict[str, Any]] = []
        self._sequence = 0

    def _append_audit(self, event: dict[str, Any]) -> None:
        self._audit.append(event)
        overflow = len(self._audit) - MAX_AUDIT_EVENTS
        if overflow > 0:
            del self._audit[:overflow]

    def approve(
        self,
        *,
        scope: str,
        workspace_id: str,
        subject_id: str,
        requested_by: str,
        approved_by: str,
        reason: str,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        now: datetime | None = None,
    ) -> ApprovalRecord:
        if scope not in ADMISSION_SCOPES:
            raise AdmissionError("admission_scope_invalid")
        workspace = _require_text(workspace_id, "workspace_id")
        subject = _require_text(subject_id, "subject_id")
        requester = _require_text(requested_by, "requested_by")
        approver = _require_text(approved_by, "approved_by")
        reason_text = _require_text(reason, "reason", max_length=MAX_REASON_LENGTH)
        if approver == requester:
            raise AdmissionDenied("approval_requires_distinct_approver")
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int):
            raise AdmissionError("ttl_seconds_invalid")
        if not MIN_TTL_SECONDS <= ttl_seconds <= MAX_TTL_SECONDS:
            raise AdmissionError("ttl_seconds_out_of_range")

        issued = _normalize_now(now)
        expires = issued + timedelta(seconds=ttl_seconds)
        self._sequence += 1
        record = ApprovalRecord(
            approval_id=str(uuid.uuid4()),
            scope=scope,
            workspace_id=workspace,
            subject_id=subject,
            requested_by=requester,
            approved_by=approver,
            reason=reason_text,
            issued_at=issued,
            expires_at=expires,
        )
        self._approvals[record.approval_id] = record
        self._append_audit({
            "event": "approval.granted",
            "approval_id": record.approval_id,
            "scope": scope,
            "workspace_id": workspace,
            "subject_id": subject,
            "requested_by": requester,
            "approved_by": approver,
            "reason": reason_text,
            "issued_at": issued.isoformat(),
            "expires_at": expires.isoformat(),
        })
        return record

    def revoke(
        self,
        *,
        approval_id: str,
        revoked_by: str,
        reason: str,
        now: datetime | None = None,
    ) -> ApprovalRecord:
        record = self._approvals.get(str(approval_id or "").strip())
        if record is None:
            raise AdmissionDenied("approval_not_found")
        if record.revoked_at is not None:
            return record

        actor = _require_text(revoked_by, "revoked_by")
        reason_text = _require_text(reason, "reason", max_length=MAX_REASON_LENGTH)
        revoked = _normalize_now(now)
        updated = ApprovalRecord(
            **{
                **record.__dict__,
                "revoked_at": revoked,
                "revoked_by": actor,
                "revocation_reason": reason_text,
            }
        )
        self._approvals[record.approval_id] = updated
        self._append_audit({
            "event": "approval.revoked",
            "approval_id": record.approval_id,
            "scope": record.scope,
            "workspace_id": record.workspace_id,
            "subject_id": record.subject_id,
            "revoked_by": actor,
            "reason": reason_text,
            "revoked_at": revoked.isoformat(),
        })
        return updated

    def get(self, approval_id: str) -> ApprovalRecord | None:
        return self._approvals.get(str(approval_id or "").strip())

    def revoke_subject(
        self,
        *,
        scope: str,
        subject_id: str,
        revoked_by: str,
        reason: str,
        now: datetime | None = None,
        workspace_id: str | None = None,
    ) -> tuple[ApprovalRecord, ...]:
        if scope not in ADMISSION_SCOPES:
            raise AdmissionError("admission_scope_invalid")
        subject = _require_text(subject_id, "subject_id")
        actor = _require_text(revoked_by, "revoked_by")
        reason_text = _require_text(reason, "reason", max_length=MAX_REASON_LENGTH)
        revoked_at = _normalize_now(now)
        workspace = _require_text(workspace_id, "workspace_id") if workspace_id is not None else None
        revoked: list[ApprovalRecord] = []
        for record in list(self._approvals.values()):
            if (
                record.scope != scope
                or record.subject_id != subject
                or record.revoked_at is not None
                or (workspace is not None and record.workspace_id != workspace)
            ):
                continue
            updated = ApprovalRecord(
                **{
                    **record.__dict__,
                    "revoked_at": revoked_at,
                    "revoked_by": actor,
                    "revocation_reason": reason_text,
                }
            )
            self._approvals[record.approval_id] = updated
            revoked.append(updated)
            self._append_audit({
                "event": "approval.revoked",
                "approval_id": record.approval_id,
                "scope": record.scope,
                "workspace_id": record.workspace_id,
                "subject_id": record.subject_id,
                "revoked_by": actor,
                "reason": reason_text,
                "revoked_at": revoked_at.isoformat(),
            })
        return tuple(revoked)

    def check(
        self,
        *,
        scope: str,
        workspace_id: str,
        subject_id: str,
        now: datetime | None = None,
        audit: bool = False,
    ) -> AdmissionDecision:
        if scope not in ADMISSION_SCOPES:
            raise AdmissionError("admission_scope_invalid")
        workspace = _require_text(workspace_id, "workspace_id")
        subject = _require_text(subject_id, "subject_id")
        current = _normalize_now(now)
        candidates = [
            record for record in self._approvals.values()
            if record.scope == scope
            and record.workspace_id == workspace
            and record.subject_id == subject
        ]
        if not candidates:
            decision = AdmissionDecision(False, "approval_missing", scope, subject)
        else:
            active = [record for record in candidates if record.is_active(current)]
            if not active:
                revoked = any(record.revoked_at is not None for record in candidates)
                decision = AdmissionDecision(
                    False,
                    "approval_revoked" if revoked else "approval_expired",
                    scope,
                    subject,
                )
            else:
                selected = max(active, key=lambda record: record.expires_at)
                decision = AdmissionDecision(
                    True,
                    "approval_active",
                    scope,
                    subject,
                    approval_id=selected.approval_id,
                    expires_at=selected.expires_at,
                )
        if audit:
            self._append_audit({
                "event": "admission.checked",
                "scope": scope,
                "workspace_id": workspace,
                "subject_id": subject,
                "allowed": decision.allowed,
                "reason": decision.reason,
                "approval_id": decision.approval_id,
                "checked_at": current.isoformat(),
            })
        return decision

    def active_approvals(
        self,
        *,
        now: datetime | None = None,
        workspace_id: str | None = None,
    ) -> tuple[ApprovalRecord, ...]:
        current = _normalize_now(now)
        workspace = _require_text(workspace_id, "workspace_id") if workspace_id is not None else None
        return tuple(
            record for record in self._approvals.values()
            if record.is_active(current)
            and (workspace is None or record.workspace_id == workspace)
        )

    def audit_events(self, *, workspace_id: str | None = None) -> tuple[dict[str, Any], ...]:
        workspace = _require_text(workspace_id, "workspace_id") if workspace_id is not None else None
        return tuple(
            dict(event) for event in self._audit
            if workspace is None or event.get("workspace_id") == workspace
        )
