"""Versioned, workspace-isolated skill registry.

The registry is the only place a skill version becomes discoverable. It owns
lifecycle, version immutability, workspace isolation and the audit trail. It
never invokes an adapter, grants authority or executes a skill.
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

logger = logging.getLogger("kdo.director.skills.registry")

from .contracts import (
    GAP_BINDING_UNAVAILABLE,
    GAP_NO_ACTIVE_SKILL,
    GAP_SKILL_DISABLED,
    GAP_SKILL_UNTRUSTED,
    GAP_VERSION_INCOMPATIBLE,
    LIFECYCLE_TRANSITIONS,
    TRUST_BUILTIN,
    TRUST_TENANT,
    TRUST_THIRD_PARTY,
    SkillConstraints,
    SkillContractError,
    SkillGap,
    SkillGapProposal,
    SkillManifest,
    SkillRequirement,
    parse_skill_ref,
    utcnow,
    version_satisfies,
    version_tuple,
)


class SkillRegistryError(RuntimeError):
    """A registry operation could not be completed safely."""

    def __init__(self, reason: str, *, detail: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class SkillAuditEvent:
    event_id: str
    action: str
    skill_id: str
    version: str
    workspace_id: str | None
    actor_id: str
    reason: str
    created_at: str
    detail: Mapping[str, Any] = field(default_factory=dict)

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "action": self.action,
            "skill_id": self.skill_id,
            "version": self.version,
            "workspace_id": self.workspace_id,
            "actor_id": self.actor_id,
            "reason": self.reason,
            "created_at": self.created_at,
            "detail": dict(self.detail),
        }


@dataclass(frozen=True)
class SkillResolution:
    requirement: SkillRequirement
    selected: SkillManifest | None
    candidates: tuple[SkillManifest, ...] = ()
    fallback: SkillManifest | None = None
    gap: SkillGap | None = None
    reason_codes: tuple[str, ...] = ()

    @property
    def resolved(self) -> bool:
        return self.selected is not None and self.gap is None

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "capability": self.requirement.capability,
            "necessity": self.requirement.necessity,
            "resolved": self.resolved,
            "selected": (
                {
                    "skill_id": self.selected.skill_id,
                    "version": self.selected.version,
                    "engine_id": self.selected.binding.engine_id,
                    "lifecycle": self.selected.lifecycle,
                    "trust_level": self.selected.trust_level,
                }
                if self.selected
                else None
            ),
            "candidates": [
                {
                    "skill_id": item.skill_id,
                    "version": item.version,
                    "lifecycle": item.lifecycle,
                    "trust_level": item.trust_level,
                }
                for item in self.candidates
            ],
            "fallback": (
                {"skill_id": self.fallback.skill_id, "version": self.fallback.version}
                if self.fallback
                else None
            ),
            "gap": self.gap.to_operator_view() if self.gap else None,
            "reason_codes": list(self.reason_codes),
        }


def _event_id(action: str, skill_id: str, version: str, workspace_id: str | None, actor_id: str, reason: str, created_at: str) -> str:
    raw = "|".join([action, skill_id, version, workspace_id or "", actor_id, reason, created_at])
    return "skill-event:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _workspace_key(workspace_id: str | None) -> str:
    return str(workspace_id or "").strip()


def _proposal_for(capability: str, *, trust_requirement: str, reason: str) -> SkillGapProposal:
    return SkillGapProposal(
        capability=capability,
        suggested_skill_id="",
        safe_next_steps=(
            "Register a manifest bound to an existing native engine or an explicitly registered in-process function.",
            "Validate the adapter contract test, then transition the skill VALIDATED -> ACTIVE.",
            "Do not invent a tool, permission or publishing path to close this gap.",
            reason,
        ),
        trust_requirement=trust_requirement,
    )


class SkillRegistry:
    """In-memory registry with optional durable persistence.

    ``store`` is an optional object exposing ``record_version``,
    ``transition_version``, ``list_versions`` and ``append_audit``. The
    in-memory state remains authoritative for the process; a durable store is a
    mirror, never a second source of execution authority.
    """

    def __init__(
        self,
        *,
        runtime_version: str = "1.0.0",
        allow_third_party_execution: bool = False,
        audit_limit: int = 2000,
        store: Any | None = None,
    ) -> None:
        self.runtime_version = str(runtime_version)
        self.allow_third_party_execution = bool(allow_third_party_execution)
        self.audit_limit = max(1, int(audit_limit))
        self.store = store
        self._versions: dict[tuple[str, str, str], SkillManifest] = {}
        self._audit: list[SkillAuditEvent] = []
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ write
    def register(
        self,
        manifest: SkillManifest,
        *,
        actor_id: str,
        workspace_id: str | None = None,
        builtin: bool = False,
    ) -> SkillManifest:
        """Register one immutable skill version.

        ``builtin=True`` is the platform path for global built-ins and is only
        accepted for ``trust_level == builtin`` manifests. Every other call is a
        tenant registration and must match its workspace exactly.
        """
        if not isinstance(manifest, SkillManifest):
            raise SkillContractError("skill_manifest_type_invalid")
        actor = str(actor_id or "").strip()
        if not actor:
            raise SkillRegistryError("skill_registration_actor_required")

        if builtin:
            if manifest.trust_level != TRUST_BUILTIN or manifest.workspace_id is not None:
                raise SkillRegistryError("builtin_registration_requires_global_builtin_manifest")
            if workspace_id not in (None, ""):
                raise SkillRegistryError("builtin_registration_cannot_be_workspace_scoped")
            if manifest.lifecycle not in ("VALIDATED", "ACTIVE", "DISABLED"):
                raise SkillRegistryError("builtin_registration_lifecycle_invalid")
        else:
            workspace = str(workspace_id or "").strip()
            if not workspace:
                raise SkillRegistryError("tenant_registration_workspace_required")
            if manifest.workspace_id != workspace:
                raise SkillRegistryError("tenant_registration_workspace_mismatch")
            if manifest.trust_level == TRUST_BUILTIN:
                raise SkillRegistryError("tenant_cannot_register_global_builtin")
            if manifest.trust_level == TRUST_THIRD_PARTY and not self.allow_third_party_execution:
                # Registration and validation are supported; execution stays
                # disabled until an operator explicitly enables the boundary.
                if manifest.lifecycle == "ACTIVE":
                    raise SkillRegistryError("third_party_skill_execution_disabled")
            if manifest.lifecycle not in ("DRAFT", "VALIDATED"):
                raise SkillRegistryError("tenant_registration_must_start_draft_or_validated")

        if not manifest.compatibility.supports(self.runtime_version):
            raise SkillRegistryError("skill_runtime_incompatible")

        key = (_workspace_key(manifest.workspace_id), manifest.skill_id, manifest.version)
        with self._lock:
            existing = self._versions.get(key)
            if existing is not None:
                if existing.fingerprint != manifest.fingerprint:
                    raise SkillRegistryError(
                        "skill_version_immutable_conflict",
                        detail=f"{manifest.skill_id}@{manifest.version}",
                    )
                return existing
            # A tenant may not shadow a global built-in capability with a
            # lower-trust manifest of the same skill id/version.
            if manifest.workspace_id is not None:
                global_key = ("", manifest.skill_id, manifest.version)
                if global_key in self._versions:
                    raise SkillRegistryError("tenant_skill_shadows_builtin_version")
            self._versions[key] = manifest
            self._append_audit(
                action="register",
                manifest=manifest,
                actor_id=actor,
                reason="initial_registration",
                detail={"fingerprint": manifest.fingerprint},
            )
        if self.store is not None:
            self._persist_version(manifest, actor)
        return manifest

    def load_persisted(self, manifest: SkillManifest, *, actor_id: str = "system:hydrate") -> SkillManifest:
        """Hydrate an exact persisted version without relaxing resolution rules.

        A durable store may contain a third-party or unverified version that was
        persisted while a broader boundary was enabled. Loading it must not make
        it selectable; ``resolve`` still enforces trust and lifecycle.
        """
        if not isinstance(manifest, SkillManifest):
            raise SkillContractError("skill_manifest_type_invalid")
        key = (_workspace_key(manifest.workspace_id), manifest.skill_id, manifest.version)
        with self._lock:
            existing = self._versions.get(key)
            if existing is not None:
                if existing.fingerprint != manifest.fingerprint:
                    raise SkillRegistryError("skill_version_immutable_conflict")
                return existing
            self._versions[key] = manifest
            self._append_audit(
                action="register",
                manifest=manifest,
                actor_id=str(actor_id or "system:hydrate")[:128],
                reason="durable_hydration",
                detail={"fingerprint": manifest.fingerprint},
            )
        return manifest

    def transition(
        self,
        skill_id: str,
        version: str,
        target: str,
        *,
        actor_id: str,
        reason: str,
        workspace_id: str | None = None,
    ) -> SkillManifest:
        actor = str(actor_id or "").strip()
        if not actor:
            raise SkillRegistryError("skill_transition_actor_required")
        if not str(reason or "").strip():
            raise SkillRegistryError("skill_transition_reason_required")
        with self._lock:
            manifest = self._visible_manifest(skill_id, version, workspace_id)
            if manifest is None:
                raise SkillRegistryError("skill_version_not_found")
            if manifest.trust_level == TRUST_BUILTIN and workspace_id is not None:
                raise SkillRegistryError("builtin_lifecycle_platform_operator_required")
            if manifest.trust_level != TRUST_BUILTIN and manifest.workspace_id != str(workspace_id or "").strip():
                raise SkillRegistryError("skill_transition_workspace_mismatch")
            allowed = LIFECYCLE_TRANSITIONS.get(manifest.lifecycle, frozenset())
            if target not in allowed:
                raise SkillRegistryError(
                    "skill_lifecycle_transition_rejected",
                    detail=f"{manifest.lifecycle}->{target}",
                )
            if target == "ACTIVE":
                if manifest.trust_level == "unverified":
                    raise SkillRegistryError("unverified_skill_cannot_activate")
                if manifest.trust_level == TRUST_THIRD_PARTY and not self.allow_third_party_execution:
                    raise SkillRegistryError("third_party_skill_execution_disabled")
            transitioned = manifest.with_lifecycle(target)
            key = (_workspace_key(transitioned.workspace_id), transitioned.skill_id, transitioned.version)
            self._versions[key] = transitioned
            self._append_audit(
                action="transition",
                manifest=transitioned,
                actor_id=actor,
                reason=str(reason)[:500],
                detail={"from": manifest.lifecycle, "to": target},
            )
        if self.store is not None:
            self._persist_transition(transitioned, actor, reason, from_state=manifest.lifecycle)
        return transitioned

    # ------------------------------------------------------------------- read
    def visible(
        self,
        workspace_id: str | None,
        *,
        lifecycle: str | None = None,
        capability: str | None = None,
        include_disabled: bool = True,
    ) -> tuple[SkillManifest, ...]:
        workspace = _workspace_key(workspace_id)
        with self._lock:
            items = [
                manifest
                for (owner, _skill_id, _version), manifest in self._versions.items()
                if owner == "" or owner == workspace
            ]
        if lifecycle is not None:
            items = [item for item in items if item.lifecycle == lifecycle]
        if capability is not None:
            items = [item for item in items if item.capability == capability]
        if not include_disabled:
            items = [item for item in items if item.lifecycle not in ("DISABLED",)]
        items.sort(key=lambda item: (item.skill_id, version_tuple(item.version), item.workspace_id or ""), reverse=True)
        return tuple(items)

    def describe(
        self,
        skill_id: str,
        workspace_id: str | None,
        *,
        version: str | None = None,
    ) -> SkillManifest | None:
        workspace = _workspace_key(workspace_id)
        with self._lock:
            if version is not None:
                return self._visible_manifest(skill_id, version, workspace_id)
            matches = [
                manifest
                for (owner, sid, _version), manifest in self._versions.items()
                if sid == skill_id and (owner == "" or owner == workspace)
            ]
        if not matches:
            return None
        matches.sort(
            key=lambda item: (
                0 if item.lifecycle == "ACTIVE" else 1,
                0 if item.workspace_id else 1,
                tuple(-part for part in version_tuple(item.version)),
            )
        )
        return matches[0]

    def versions(self, skill_id: str, workspace_id: str | None) -> tuple[SkillManifest, ...]:
        workspace = _workspace_key(workspace_id)
        with self._lock:
            items = [
                manifest
                for (owner, sid, _version), manifest in self._versions.items()
                if sid == skill_id and (owner == "" or owner == workspace)
            ]
        items.sort(key=lambda item: version_tuple(item.version), reverse=True)
        return tuple(items)

    def resolve(
        self,
        requirement: SkillRequirement,
        workspace_id: str | None,
        *,
        constraints: SkillConstraints | None = None,
        available_engines: Iterable[str] | None = None,
        runtime_version: str | None = None,
        allow_handoff: bool = True,
    ) -> SkillResolution:
        if not isinstance(requirement, SkillRequirement):
            raise SkillContractError("skill_requirement_type_invalid")
        runtime = str(runtime_version or self.runtime_version)
        engine_set = None if available_engines is None else {str(item) for item in available_engines}
        visible = self.visible(workspace_id)
        matching = [item for item in visible if item.capability == requirement.capability]
        if not matching:
            gap = self._gap(
                requirement,
                kind=GAP_NO_ACTIVE_SKILL,
                reason="no_skill_registered_for_capability",
                workspace_id=workspace_id,
            )
            return SkillResolution(requirement=requirement, selected=None, gap=gap, reason_codes=("no_skill_registered",))

        active = [item for item in matching if item.lifecycle == "ACTIVE"]
        if not active:
            gap = self._gap(
                requirement,
                kind=GAP_SKILL_DISABLED,
                reason="matching_skills_exist_but_none_is_active",
                workspace_id=workspace_id,
            )
            return SkillResolution(
                requirement=requirement,
                selected=None,
                candidates=tuple(matching),
                gap=gap,
                reason_codes=("no_active_skill",),
            )

        eligible: list[SkillManifest] = []
        trust_blocked = False
        version_blocked = False
        binding_blocked = False
        constraint_blocked = False
        for manifest in active:
            if manifest.trust_level == TRUST_THIRD_PARTY and not self.allow_third_party_execution:
                trust_blocked = True
                continue
            if manifest.trust_level == "unverified":
                trust_blocked = True
                continue
            if not manifest.compatibility.supports(runtime):
                version_blocked = True
                continue
            if constraints is not None and not constraints.permits(manifest):
                constraint_blocked = True
                continue
            if not allow_handoff and manifest.requires_governed_handoff:
                constraint_blocked = True
                continue
            if (
                engine_set is not None
                and not manifest.requires_governed_handoff
                and manifest.binding.engine_id not in engine_set
            ):
                binding_blocked = True
                continue
            eligible.append(manifest)

        if not eligible:
            if trust_blocked:
                kind, reason = GAP_SKILL_UNTRUSTED, "skill_trust_level_not_allowed"
            elif version_blocked:
                kind, reason = GAP_VERSION_INCOMPATIBLE, "skill_runtime_incompatible"
            elif binding_blocked:
                kind, reason = GAP_BINDING_UNAVAILABLE, "skill_binding_engine_unavailable"
            elif constraint_blocked:
                kind, reason = "skill_constraint_violation", "skill_constraints_excluded_all_candidates"
            else:
                kind, reason = GAP_NO_ACTIVE_SKILL, "no_selectable_skill"
            gap = self._gap(requirement, kind=kind, reason=reason, workspace_id=workspace_id)
            return SkillResolution(
                requirement=requirement,
                selected=None,
                candidates=tuple(active),
                gap=gap,
                reason_codes=(reason,),
            )

        eligible.sort(
            key=lambda item: (
                0 if item.trust_level == TRUST_BUILTIN else 1,
                0 if item.workspace_id else 1,
                tuple(-part for part in version_tuple(item.version)),
                item.skill_id,
            )
        )
        selected = eligible[0]
        fallback = self._resolve_fallback(
            selected,
            workspace_id,
            constraints=constraints,
            engine_set=engine_set,
            runtime=runtime,
            allow_handoff=allow_handoff,
        )
        reasons = ("active_skill_selected",)
        if fallback is not None:
            reasons = reasons + ("fallback_available",)
        return SkillResolution(
            requirement=requirement,
            selected=selected,
            candidates=tuple(eligible),
            fallback=fallback,
            reason_codes=reasons,
        )

    def resolve_reference(
        self,
        reference: str,
        workspace_id: str | None,
        *,
        constraints: SkillConstraints | None = None,
        available_engines: Iterable[str] | None = None,
        runtime_version: str | None = None,
    ) -> SkillManifest | None:
        skill_id, constraint = parse_skill_ref(reference)
        candidates = [
            item
            for item in self.versions(skill_id, workspace_id)
            if item.lifecycle == "ACTIVE" and version_satisfies(item.version, constraint)
        ]
        if not candidates:
            return None
        engine_set = None if available_engines is None else {str(item) for item in available_engines}
        runtime = str(runtime_version or self.runtime_version)
        for manifest in sorted(candidates, key=lambda item: version_tuple(item.version), reverse=True):
            if manifest.trust_level == TRUST_THIRD_PARTY and not self.allow_third_party_execution:
                continue
            if manifest.trust_level == "unverified":
                continue
            if not manifest.compatibility.supports(runtime):
                continue
            if constraints is not None and not constraints.permits(manifest):
                continue
            if (
                engine_set is not None
                and not manifest.requires_governed_handoff
                and manifest.binding.engine_id not in engine_set
            ):
                continue
            return manifest
        return None

    def catalogue_fingerprint(self, workspace_id: str | None) -> str:
        payload = [
            {
                "skill_id": item.skill_id,
                "version": item.version,
                "lifecycle": item.lifecycle,
                "workspace_id": item.workspace_id,
                "fingerprint": item.fingerprint,
                "trust_level": item.trust_level,
            }
            for item in self.visible(workspace_id)
        ]
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def audit_events(self, workspace_id: str | None, *, limit: int = 100) -> tuple[SkillAuditEvent, ...]:
        workspace = _workspace_key(workspace_id)
        with self._lock:
            items = [
                event
                for event in self._audit
                if _workspace_key(event.workspace_id) == workspace
            ]
        return tuple(items[-max(1, min(int(limit), self.audit_limit)) :])

    # --------------------------------------------------------------- helpers
    def _visible_manifest(self, skill_id: str, version: str, workspace_id: str | None) -> SkillManifest | None:
        workspace = _workspace_key(workspace_id)
        for owner in ((workspace, "") if workspace else ("",)):
            manifest = self._versions.get((owner, skill_id, version))
            if manifest is not None:
                return manifest
        return None

    def _resolve_fallback(
        self,
        selected: SkillManifest,
        workspace_id: str | None,
        *,
        constraints: SkillConstraints | None,
        engine_set: set[str] | None,
        runtime: str,
        allow_handoff: bool,
    ) -> SkillManifest | None:
        for reference in selected.fallback_skill_ids:
            manifest = self.resolve_reference(
                reference,
                workspace_id,
                constraints=constraints,
                available_engines=engine_set,
                runtime_version=runtime,
            )
            if manifest is None:
                continue
            if not allow_handoff and manifest.requires_governed_handoff:
                continue
            return manifest
        return None

    def _gap(self, requirement: SkillRequirement, *, kind: str, reason: str, workspace_id: str | None) -> SkillGap:
        trust_requirement = TRUST_TENANT
        return SkillGap(
            capability=requirement.capability,
            kind=kind,
            blocking=requirement.blocking,
            reason_codes=(reason,),
            proposal=_proposal_for(requirement.capability, trust_requirement=trust_requirement, reason=reason),
            task_id=requirement.task_id,
        )

    def _append_audit(
        self,
        *,
        action: str,
        manifest: SkillManifest,
        actor_id: str,
        reason: str,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        created = utcnow()
        event = SkillAuditEvent(
            event_id=_event_id(action, manifest.skill_id, manifest.version, manifest.workspace_id, actor_id, reason, created),
            action=action,
            skill_id=manifest.skill_id,
            version=manifest.version,
            workspace_id=manifest.workspace_id,
            actor_id=actor_id,
            reason=reason,
            created_at=created,
            detail=dict(detail or {}),
        )
        self._audit.append(event)
        if len(self._audit) > self.audit_limit:
            del self._audit[: len(self._audit) - self.audit_limit]
        self._persist_audit(event)

    def _persist_version(self, manifest: SkillManifest, actor_id: str) -> None:
        record = getattr(self.store, "record_version", None)
        if not callable(record):
            return
        try:
            record(manifest.to_operator_view(include_schemas=True), actor_id=actor_id)
        except Exception:
            logger.warning("director_skill_version_persistence_failed", exc_info=True)

    def _persist_transition(self, manifest: SkillManifest, actor_id: str, reason: str, *, from_state: str) -> None:
        transition = getattr(self.store, "transition_version", None)
        if not callable(transition):
            return
        try:
            transition(
                skill_id=manifest.skill_id,
                version=manifest.version,
                workspace_id=manifest.workspace_id,
                target=manifest.lifecycle,
                from_state=from_state,
                actor_id=actor_id,
                reason=reason,
            )
        except Exception:
            logger.warning("director_skill_transition_persistence_failed", exc_info=True)

    def _persist_audit(self, event: SkillAuditEvent) -> None:
        append = getattr(self.store, "append_audit", None)
        if not callable(append):
            return
        try:
            append(event.to_operator_view(), actor_id=event.actor_id)
        except Exception:
            logger.warning("director_skill_audit_persistence_failed", exc_info=True)


__all__ = ["SkillAuditEvent", "SkillRegistry", "SkillRegistryError", "SkillResolution"]
