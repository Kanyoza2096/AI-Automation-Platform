"""Deterministic, workspace-scoped entity resolution.

A multi-sector platform talks about the same customer, brand, order and incident
under different identifiers in every system. Without resolution there is no
cross-sector reasoning, only per-sector silos.

Resolution here is deliberately conservative:

* exact identifiers win;
* aliases are matched only when they are unambiguous;
* attribute matching is limited to a fixed key set with normalised values;
* more than one candidate is reported as ``ambiguous`` and **never** merged;
* nothing crosses a workspace boundary, ever.

Ambiguity is a first-class outcome, not a failure to hide. A silent merge is how
a support ticket ends up attached to the wrong customer.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

ATTRIBUTE_KEYS = frozenset({"email", "domain", "phone", "name", "external_ref"})

_WHITESPACE = re.compile(r"\s+")
_NON_DIGITS = re.compile(r"\D+")


class EntityContractError(ValueError):
    """Invalid entity input."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class EntityConflict(ValueError):
    """An alias already points at a different entity in the same workspace."""

    def __init__(self, reason: str, *, detail: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


def _text(value: Any, *, name: str, limit: int = 256) -> str:
    raw = "" if value is None else str(value).strip()
    if not raw:
        raise EntityContractError(f"{name}_required")
    if len(raw) > limit:
        raise EntityContractError(f"{name}_too_long")
    return raw


def normalize_attribute(key: str, value: Any) -> str:
    """Normalise an attribute value for exact comparison only."""

    if key not in ATTRIBUTE_KEYS:
        raise EntityContractError("attribute_key_unsupported")
    raw = "" if value is None else str(value).strip()
    if not raw:
        raise EntityContractError("attribute_value_required")
    if key == "phone":
        digits = _NON_DIGITS.sub("", raw)
        if len(digits) < 6:
            raise EntityContractError("attribute_phone_invalid")
        return digits
    if key == "domain":
        return raw.casefold().lstrip("@").removeprefix("www.")
    return _WHITESPACE.sub(" ", raw.casefold())


@dataclass(frozen=True)
class EntityRef:
    workspace_id: str
    kind: str
    entity_id: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "workspace_id", _text(self.workspace_id, name="entity_workspace_id", limit=128))
        object.__setattr__(self, "kind", _text(self.kind, name="entity_kind", limit=64).casefold())
        object.__setattr__(self, "entity_id", _text(self.entity_id, name="entity_id", limit=128))

    def to_operator_view(self) -> dict[str, str]:
        return {"workspace_id": self.workspace_id, "kind": self.kind, "entity_id": self.entity_id}


@dataclass(frozen=True)
class EntityAlias:
    source_system: str
    external_id: str
    kind: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "source_system", _text(self.source_system, name="alias_source_system", limit=64).casefold()
        )
        object.__setattr__(self, "external_id", _text(self.external_id, name="alias_external_id", limit=256))
        object.__setattr__(self, "kind", _text(self.kind, name="alias_kind", limit=64).casefold())


@dataclass(frozen=True)
class ResolutionResult:
    resolved: bool
    method: str
    confidence: float = 0.0
    entity: EntityRef | None = None
    candidates: tuple[EntityRef, ...] = ()
    provenance: tuple[str, ...] = ()

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "resolved": self.resolved,
            "method": self.method,
            "confidence": round(float(self.confidence), 4),
            "entity": self.entity.to_operator_view() if self.entity else None,
            "candidates": [candidate.to_operator_view() for candidate in self.candidates],
            "provenance": list(self.provenance),
        }


class EntityResolver:
    """In-memory, workspace-partitioned resolver.

    Persistence is the caller's concern; this class is the deterministic rule
    set so that the same records always resolve the same way.
    """

    def __init__(self) -> None:
        self._entities: dict[tuple[str, str, str], EntityRef] = {}
        self._aliases: dict[tuple[str, str, str, str], EntityRef] = {}
        self._attributes: dict[tuple[str, str, str, str], set[str]] = {}

    def register(
        self,
        entity: EntityRef,
        *,
        aliases: Sequence[EntityAlias] = (),
        attributes: Mapping[str, Any] | None = None,
    ) -> EntityRef:
        key = (entity.workspace_id, entity.kind, entity.entity_id)
        existing = self._entities.get(key)
        if existing is None:
            self._entities[key] = entity
        elif existing != entity:
            raise EntityConflict("entity_identity_conflict")

        for alias in aliases:
            if alias.kind != entity.kind:
                raise EntityContractError("alias_kind_mismatch")
            alias_key = (entity.workspace_id, entity.kind, alias.source_system, alias.external_id)
            owner = self._aliases.get(alias_key)
            if owner is not None and owner != entity:
                raise EntityConflict(
                    "alias_bound_to_other_entity",
                    detail=f"{alias.source_system}:{alias.external_id}",
                )
            self._aliases[alias_key] = entity

        for attr_key, attr_value in (attributes or {}).items():
            normalized = normalize_attribute(str(attr_key).strip().casefold(), attr_value)
            bucket = self._attributes.setdefault(
                (entity.workspace_id, entity.kind, str(attr_key).strip().casefold(), normalized), set()
            )
            bucket.add(entity.entity_id)

        return entity

    def resolve(
        self,
        *,
        workspace_id: str,
        kind: str,
        entity_id: str | None = None,
        aliases: Iterable[EntityAlias] = (),
        attributes: Mapping[str, Any] | None = None,
    ) -> ResolutionResult:
        workspace = _text(workspace_id, name="entity_workspace_id", limit=128)
        entity_kind = _text(kind, name="entity_kind", limit=64).casefold()

        if entity_id:
            candidate = self._entities.get((workspace, entity_kind, str(entity_id).strip()))
            if candidate is not None:
                return ResolutionResult(
                    resolved=True,
                    method="exact_id",
                    confidence=1.0,
                    entity=candidate,
                    provenance=(f"exact_id:{entity_kind}:{candidate.entity_id}",),
                )

        alias_hits: dict[str, EntityRef] = {}
        for alias in aliases:
            if alias.kind != entity_kind:
                continue
            found = self._aliases.get((workspace, entity_kind, alias.source_system, alias.external_id))
            if found is not None:
                alias_hits[found.entity_id] = found
        if alias_hits:
            return self._select(
                tuple(alias_hits.values()),
                method="alias",
                confidence=0.9,
                provenance=tuple(sorted(f"alias:{entity_id}" for entity_id in alias_hits)),
            )

        attribute_hits: dict[str, EntityRef] = {}
        for attr_key, attr_value in (attributes or {}).items():
            normalized = normalize_attribute(str(attr_key).strip().casefold(), attr_value)
            for found_id in self._attributes.get(
                (workspace, entity_kind, str(attr_key).strip().casefold(), normalized), set()
            ):
                entity = self._entities.get((workspace, entity_kind, found_id))
                if entity is not None:
                    attribute_hits[found_id] = entity
        if attribute_hits:
            return self._select(
                tuple(attribute_hits.values()),
                method="attribute",
                confidence=0.7,
                provenance=tuple(sorted(f"attribute:{entity_id}" for entity_id in attribute_hits)),
            )

        return ResolutionResult(resolved=False, method="none")

    @staticmethod
    def _select(
        candidates: tuple[EntityRef, ...], *, method: str, confidence: float, provenance: tuple[str, ...]
    ) -> ResolutionResult:
        ordered = tuple(sorted(candidates, key=lambda entity: entity.entity_id))
        if len(ordered) == 1:
            return ResolutionResult(
                resolved=True,
                method=method,
                confidence=confidence,
                entity=ordered[0],
                provenance=provenance,
            )
        return ResolutionResult(
            resolved=False,
            method="ambiguous",
            confidence=0.0,
            candidates=ordered,
            provenance=provenance,
        )
