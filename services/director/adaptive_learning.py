"""Safe adaptive learning and memory admission.

Learning is derived only from verified, independent outcomes. Unverified or
single-sample observations are quarantined. Learning updates are bounded,
workspace-scoped, reversible, and never modify policy, permissions, or
execution authority.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import hashlib
from typing import Any, Mapping, Sequence


LEARNING_SCHEMA = "kdo.adaptive-learning.v1"
PROTECTED_KEYS = frozenset(
    {
        "authority",
        "execution_authority",
        "permission",
        "permissions",
        "policy",
        "workspace_policy",
        "allowlist",
        "allowed_specialists",
        "auto_admit_actions",
        "approval_modes",
        "max_tasks",
        "role",
    }
)


class LearningGateError(ValueError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text(value: Any, name: str, *, limit: int = 128) -> str:
    value = str(value or "").strip()
    if not value:
        raise LearningGateError(f"{name}_required")
    if len(value) > limit:
        raise LearningGateError(f"{name}_too_long")
    return value


@dataclass(frozen=True)
class LearningObservation:
    workspace_id: str
    mission_id: str
    task_id: str
    capability: str
    outcome: str
    verified: bool
    independent: bool
    evidence_refs: tuple[str, ...]
    observed_at: str = field(default_factory=_now)
    authority: str = "none"
    verification: Any = None

    def __post_init__(self) -> None:
        _text(self.workspace_id, "learning_workspace_id")
        _text(self.mission_id, "learning_mission_id")
        _text(self.task_id, "learning_task_id")
        _text(self.capability, "learning_capability")
        _text(self.outcome, "learning_outcome", limit=2000)
        if not isinstance(self.verified, bool) or not isinstance(self.independent, bool):
            raise LearningGateError("learning_verification_flags_must_be_boolean")
        if not all(isinstance(item, str) and item.strip() for item in self.evidence_refs):
            raise LearningGateError("learning_evidence_refs_invalid")
        if self.authority != "none":
            raise LearningGateError("learning_observation_cannot_carry_authority")

    def admissible(self) -> bool:
        return self.verified and self.independent and bool(self.evidence_refs)

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace_id": self.workspace_id,
            "mission_id": self.mission_id,
            "task_id": self.task_id,
            "capability": self.capability,
            "outcome": self.outcome,
            "verified": self.verified,
            "independent": self.independent,
            "evidence_refs": list(self.evidence_refs),
            "observed_at": self.observed_at,
            "authority": self.authority,
        }


@dataclass(frozen=True)
class LearningUpdate:
    update_id: str
    workspace_id: str
    key: str
    previous_value: float
    new_value: float
    sample_count: int
    confidence: float
    reason: str
    evidence_refs: tuple[str, ...]
    applied_at: str = field(default_factory=_now)
    rolled_back: bool = False
    schema_version: str = LEARNING_SCHEMA

    def __post_init__(self) -> None:
        _text(self.update_id, "learning_update_id", limit=128)
        _text(self.workspace_id, "learning_update_workspace_id")
        _text(self.key, "learning_update_key", limit=128)
        _text(self.reason, "learning_update_reason", limit=500)
        if self.schema_version != LEARNING_SCHEMA:
            raise LearningGateError("unsupported_learning_schema")
        if isinstance(self.sample_count, bool) or self.sample_count < 1:
            raise LearningGateError("learning_sample_count_invalid")
        if isinstance(self.confidence, bool) or not 0.0 <= float(self.confidence) <= 1.0:
            raise LearningGateError("learning_confidence_invalid")
        if not all(isinstance(item, str) and item.strip() for item in self.evidence_refs):
            raise LearningGateError("learning_update_evidence_invalid")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "update_id": self.update_id,
            "workspace_id": self.workspace_id,
            "key": self.key,
            "previous_value": self.previous_value,
            "new_value": self.new_value,
            "sample_count": self.sample_count,
            "confidence": self.confidence,
            "reason": self.reason,
            "evidence_refs": list(self.evidence_refs),
            "applied_at": self.applied_at,
            "rolled_back": self.rolled_back,
            "execution_authority_granted": False,
        }


@dataclass
class _Value:
    value: float
    sample_count: int
    confidence: float


class AdaptiveLearningGate:
    """Bounded, reversible learning over verified outcomes."""

    def __init__(
        self,
        *,
        min_samples: int = 2,
        max_step: float = 0.25,
        verification_authority: Any = None,
        evidence_registry: Any = None,
    ) -> None:
        if isinstance(min_samples, bool) or not isinstance(min_samples, int) or min_samples < 1:
            raise LearningGateError("learning_min_samples_invalid")
        if not 0.0 < float(max_step) <= 1.0:
            raise LearningGateError("learning_max_step_invalid")
        self.min_samples = min_samples
        self.max_step = float(max_step)
        self.verification_authority = verification_authority
        self.evidence_registry = evidence_registry
        self._values: dict[tuple[str, str], _Value] = {}
        self._updates: list[LearningUpdate] = []
        self._quarantine: list[dict[str, Any]] = []

    def _has_trusted_evidence(self, observation: LearningObservation) -> bool:
        from services.director.evidence_verification import VerificationRecord

        verification = observation.verification
        if not isinstance(verification, VerificationRecord):
            return False
        if self.verification_authority is None or self.evidence_registry is None:
            return False
        if (
            verification.result != "PASS"
            or verification.independent is not True
            or not verification.producer_id
            or verification.verifier_id == verification.producer_id
            or verification.workspace_id != observation.workspace_id
            or verification.mission_id != observation.mission_id
            or verification.task_id != observation.task_id
            or not set(observation.evidence_refs).issubset(set(verification.evidence_refs))
            or not self.verification_authority.is_issued(verification)
        ):
            return False
        try:
            self.evidence_registry.validate_refs(
                tuple(observation.evidence_refs),
                workspace_id=observation.workspace_id,
                mission_id=observation.mission_id,
                task_id=observation.task_id,
                checked_evidence_hashes=tuple(verification.checked_evidence_hashes),
            )
        except Exception:
            return False
        return True

    def observe(
        self,
        observation: LearningObservation,
        *,
        key: str,
        target_value: float,
        reason: str,
    ) -> LearningUpdate | None:
        key = _text(key, "learning_key", limit=128)
        if key in PROTECTED_KEYS:
            raise LearningGateError("learning_protected_key_rejected")
        if not observation.admissible() or not self._has_trusted_evidence(observation):
            self._quarantine.append(
                {
                    "observation": observation.to_dict(),
                    "reason": "unverified_or_non_independent",
                }
            )
            return None
        workspace_key = (observation.workspace_id, key)
        current = self._values.get(workspace_key, _Value(0.0, 0, 0.0))
        sample_count = current.sample_count + 1
        if sample_count < self.min_samples:
            self._values[workspace_key] = _Value(
                current.value, sample_count, current.confidence
            )
            return None
        requested = float(target_value)
        if not 0.0 <= requested <= 1.0:
            raise LearningGateError("learning_target_value_invalid")
        delta = max(-self.max_step, min(self.max_step, requested - current.value))
        new_value = round(current.value + delta, 6)
        confidence = round(min(1.0, sample_count / (sample_count + 2)), 6)
        update = LearningUpdate(
            update_id="learning:" + hashlib.sha256(
                f"{observation.workspace_id}:{key}:{observation.task_id}:{sample_count}".encode()
            ).hexdigest()[:32],
            workspace_id=observation.workspace_id,
            key=key,
            previous_value=current.value,
            new_value=new_value,
            sample_count=sample_count,
            confidence=confidence,
            reason=_text(reason, "learning_reason", limit=500),
            evidence_refs=observation.evidence_refs,
        )
        self._values[workspace_key] = _Value(new_value, sample_count, confidence)
        self._updates.append(update)
        return update

    def restore(
        self,
        *,
        state_rows: Sequence[Mapping[str, Any]] = (),
        update_rows: Sequence[Mapping[str, Any]] = (),
    ) -> None:
        """Restore only previously persisted, workspace-scoped learning state."""
        restored_values: dict[tuple[str, str], _Value] = {}
        for row in state_rows:
            if not isinstance(row, Mapping):
                continue
            workspace_id = str(row.get("workspace_id") or "").strip()
            key = str(row.get("learning_key") or "").strip()
            value = row.get("value")
            sample_count = row.get("sample_count")
            confidence = row.get("confidence")
            if (
                not workspace_id or not key or key in PROTECTED_KEYS
                or isinstance(value, bool) or not isinstance(value, (int, float))
                or not 0.0 <= float(value) <= 1.0
                or isinstance(sample_count, bool) or not isinstance(sample_count, int)
                or sample_count < 0
                or isinstance(confidence, bool) or not isinstance(confidence, (int, float))
                or not 0.0 <= float(confidence) <= 1.0
            ):
                raise LearningGateError("persisted_learning_state_invalid")
            restored_values[(workspace_id, key)] = _Value(
                float(value), int(sample_count), float(confidence)
            )
        restored_updates: list[LearningUpdate] = []
        for raw in update_rows:
            if not isinstance(raw, Mapping):
                continue
            try:
                update = LearningUpdate(
                    update_id=str(raw.get("update_id") or ""),
                    workspace_id=str(raw.get("workspace_id") or ""),
                    key=str(raw.get("key") or ""),
                    previous_value=float(raw.get("previous_value")),
                    new_value=float(raw.get("new_value")),
                    sample_count=int(raw.get("sample_count")),
                    confidence=float(raw.get("confidence")),
                    reason=str(raw.get("reason") or ""),
                    evidence_refs=tuple(str(value) for value in (raw.get("evidence_refs") or ())),
                    applied_at=str(raw.get("applied_at") or _now()),
                    rolled_back=raw.get("rolled_back") is True,
                    schema_version=str(raw.get("schema_version") or LEARNING_SCHEMA),
                )
            except Exception as exc:
                raise LearningGateError("persisted_learning_update_invalid") from exc
            restored_updates.append(update)
        self._values.update(restored_values)
        known = {item.update_id for item in self._updates}
        self._updates.extend(
            item for item in restored_updates if item.update_id not in known
        )

    def state_for(self, workspace_id: str, key: str) -> dict[str, Any] | None:
        value = self._values.get((str(workspace_id), str(key)))
        if value is None:
            return None
        return {
            "workspace_id": str(workspace_id),
            "learning_key": str(key),
            "value": value.value,
            "sample_count": value.sample_count,
            "confidence": value.confidence,
        }

    def get(self, workspace_id: str, key: str) -> float | None:
        value = self._values.get((workspace_id, key))
        return value.value if value else None

    def rollback(self, update_id: str) -> LearningUpdate:
        for index, update in enumerate(self._updates):
            if update.update_id != update_id:
                continue
            if update.rolled_back:
                raise LearningGateError("learning_update_already_rolled_back")
            rolled_back = replace(update, rolled_back=True)
            self._updates[index] = rolled_back
            self._values[(update.workspace_id, update.key)] = _Value(
                update.previous_value, update.sample_count, update.confidence
            )
            return rolled_back
        raise LearningGateError("learning_update_not_found")

    @property
    def quarantine(self) -> tuple[dict[str, Any], ...]:
        return tuple(self._quarantine)

    @property
    def updates(self) -> tuple[LearningUpdate, ...]:
        return tuple(self._updates)


__all__ = [
    "AdaptiveLearningGate",
    "LEARNING_SCHEMA",
    "LearningGateError",
    "LearningObservation",
    "LearningUpdate",
    "PROTECTED_KEYS",
]
