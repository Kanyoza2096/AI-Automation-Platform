"""Read-only command-center truth contract.

Every operator-visible section carries a state, named source, observation time,
freshness and evidence references. Missing or stale data is never replaced with
a plausible value. The read model has no execution path.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Sequence


TRUTH_STATES = frozenset({"AVAILABLE", "STALE", "UNAVAILABLE", "UNKNOWN"})
DEFAULT_MAX_AGE_SECONDS = 300


class CommandCenterTruthError(ValueError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _text(value: Any, name: str, *, limit: int = 128) -> str:
    value = str(value or "").strip()
    if not value:
        raise CommandCenterTruthError(f"{name}_required")
    if len(value) > limit:
        raise CommandCenterTruthError(f"{name}_too_long")
    return value


def _parse(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise CommandCenterTruthError("section_observed_at_invalid") from exc
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


@dataclass(frozen=True)
class SectionTruth:
    workspace_id: str
    section: str
    state: str
    source: str
    observed_at: str | None
    freshness_seconds: int | None
    evidence_refs: tuple[str, ...]
    payload: Mapping[str, Any] | None
    reason: str
    read_only: bool = True
    execution_authority_granted: bool = False

    def __post_init__(self) -> None:
        _text(self.workspace_id, "section_workspace_id")
        _text(self.section, "section_name")
        if self.state not in TRUTH_STATES:
            raise CommandCenterTruthError("section_state_invalid")
        if not isinstance(self.read_only, bool) or not self.read_only:
            raise CommandCenterTruthError("command_center_section_must_be_read_only")
        if self.execution_authority_granted:
            raise CommandCenterTruthError("command_center_section_cannot_grant_authority")

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace_id": self.workspace_id,
            "section": self.section,
            "state": self.state,
            "source": self.source,
            "observed_at": self.observed_at,
            "freshness_seconds": self.freshness_seconds,
            "evidence_refs": list(self.evidence_refs),
            "payload": dict(self.payload) if self.payload is not None else None,
            "reason": self.reason,
            "read_only": True,
            "execution_authority_granted": False,
        }


@dataclass(frozen=True)
class CommandCenterSnapshot:
    workspace_id: str
    generated_at: str
    sections: tuple[SectionTruth, ...]
    read_only: bool = True
    can_execute: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace_id": self.workspace_id,
            "generated_at": self.generated_at,
            "sections": [section.to_dict() for section in self.sections],
            "read_only": True,
            "can_execute": False,
        }


class CommandCenterReadModel:
    def __init__(self, *, now: Any = None) -> None:
        self._now = now or _now
        self._sections: dict[tuple[str, str], SectionTruth] = {}

    def publish(
        self,
        *,
        workspace_id: str,
        section: str,
        source: str | None,
        payload: Mapping[str, Any] | None,
        observed_at: Any = None,
        evidence_refs: Sequence[str] = (),
        max_age_seconds: int = DEFAULT_MAX_AGE_SECONDS,
    ) -> SectionTruth:
        workspace = _text(workspace_id, "section_workspace_id")
        name = _text(section, "section_name")
        if isinstance(max_age_seconds, bool) or not isinstance(max_age_seconds, int) or max_age_seconds < 1:
            raise CommandCenterTruthError("section_max_age_invalid")
        refs = tuple(str(item) for item in evidence_refs if str(item).strip())
        source_value = str(source or "").strip()
        if not source_value:
            truth = self._build(workspace, name, "UNAVAILABLE", "", None, None, refs, None, "source_missing")
            self._sections[(workspace, name)] = truth
            return truth
        if payload is None:
            truth = self._build(workspace, name, "UNAVAILABLE", source_value, None, None, refs, None, "payload_missing")
            self._sections[(workspace, name)] = truth
            return truth
        observed = _parse(observed_at)
        if observed is None:
            truth = self._build(workspace, name, "UNKNOWN", source_value, None, None, refs, payload, "observed_at_missing")
            self._sections[(workspace, name)] = truth
            return truth
        age = max(0, int((self._now() - observed).total_seconds()))
        if age > max_age_seconds:
            truth = self._build(
                workspace,
                name,
                "STALE",
                source_value,
                observed,
                age,
                refs,
                payload,
                "source_stale",
            )
        else:
            truth = self._build(
                workspace,
                name,
                "AVAILABLE",
                source_value,
                observed,
                age,
                refs,
                payload,
                "source_fresh",
            )
        self._sections[(workspace, name)] = truth
        return truth

    def _build(
        self,
        workspace_id: str,
        section: str,
        state: str,
        source: str,
        observed: datetime | None,
        age: int | None,
        refs: tuple[str, ...],
        payload: Mapping[str, Any] | None,
        reason: str,
    ) -> SectionTruth:
        return SectionTruth(
            workspace_id=workspace_id,
            section=section,
            state=state,
            source=source,
            observed_at=observed.isoformat() if observed else None,
            freshness_seconds=age,
            evidence_refs=refs,
            payload=dict(payload) if payload is not None else None,
            reason=reason,
        )

    def section(self, workspace_id: str, name: str) -> SectionTruth | None:
        workspace = _text(workspace_id, "section_workspace_id")
        return self._sections.get((workspace, str(name)))

    def snapshot(self, workspace_id: str) -> CommandCenterSnapshot:
        workspace = _text(workspace_id, "snapshot_workspace_id")
        return CommandCenterSnapshot(
            workspace_id=workspace,
            generated_at=self._now().isoformat(),
            sections=tuple(
                section for (scope, _), section in self._sections.items()
                if scope == workspace
            ),
        )


__all__ = [
    "CommandCenterReadModel",
    "CommandCenterSnapshot",
    "CommandCenterTruthError",
    "DEFAULT_MAX_AGE_SECONDS",
    "SectionTruth",
    "TRUTH_STATES",
]
