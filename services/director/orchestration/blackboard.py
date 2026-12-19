"""Append-only mission blackboard.

A wave of agents that cannot see each other's output is a fan-out, not a swarm.
This is the shared surface they write to and read from: typed artifacts with an
author, a version, provenance and an optional supersede link.

The board is intentionally a contract, not a store. It never persists, never
calls a model, and never grants authority. It enforces the rules that make
collaboration safe to reason about:

* append-only - an artifact id is written once;
* idempotent - republishing an identical artifact is a no-op;
* versioned - version N requires N-1 for the same author/kind/task;
* mission- and workspace-scoped - no cross-tenant read, ever;
* supersede links must resolve inside the same mission.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

BLACKBOARD_SCHEMA = "kdo.director.blackboard.v1"

ARTIFACT_KINDS = frozenset({"draft", "critique", "finding", "revision", "verdict", "source"})


class BlackboardError(ValueError):
    def __init__(self, reason: str, *, detail: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


def _text(value: Any, *, name: str, limit: int = 200, allow_empty: bool = False) -> str:
    raw = "" if value is None else str(value).strip()
    if not raw and not allow_empty:
        raise BlackboardError(f"{name}_required")
    if len(raw) > limit:
        raise BlackboardError(f"{name}_too_long")
    return raw


@dataclass(frozen=True)
class Artifact:
    artifact_id: str
    mission_id: str
    workspace_id: str
    kind: str
    author_role: str
    task_id: str
    version: int = 1
    content_ref: str = ""
    supersedes: str = ""
    provenance: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "artifact_id", _text(self.artifact_id, name="artifact_id", limit=128))
        object.__setattr__(self, "mission_id", _text(self.mission_id, name="artifact_mission_id", limit=128))
        object.__setattr__(self, "workspace_id", _text(self.workspace_id, name="artifact_workspace_id", limit=128))
        kind = _text(self.kind, name="artifact_kind", limit=32).lower()
        if kind not in ARTIFACT_KINDS:
            raise BlackboardError("artifact_kind_unsupported", detail=kind)
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "author_role", _text(self.author_role, name="artifact_author_role", limit=128))
        object.__setattr__(self, "task_id", _text(self.task_id, name="artifact_task_id", limit=128))
        if not isinstance(self.version, int) or isinstance(self.version, bool) or self.version < 1:
            raise BlackboardError("artifact_version_invalid")
        object.__setattr__(self, "content_ref", _text(self.content_ref, name="artifact_content_ref", limit=512, allow_empty=True))
        object.__setattr__(self, "supersedes", _text(self.supersedes, name="artifact_supersedes", limit=128, allow_empty=True))
        object.__setattr__(self, "provenance", tuple(str(item)[:200] for item in (self.provenance or ())))

    @property
    def stream_key(self) -> tuple[str, str, str]:
        return (self.kind, self.author_role, self.task_id)

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "mission_id": self.mission_id,
            "kind": self.kind,
            "author_role": self.author_role,
            "task_id": self.task_id,
            "version": self.version,
            "content_ref": self.content_ref,
            "supersedes": self.supersedes,
            "provenance": list(self.provenance),
        }


class Blackboard:
    """In-memory, mission-partitioned artifact log."""

    def __init__(self) -> None:
        self._artifacts: dict[str, Artifact] = {}
        self._streams: dict[tuple[str, str, str, str], list[str]] = {}

    def publish(self, artifact: Artifact) -> Artifact:
        existing = self._artifacts.get(artifact.artifact_id)
        if existing is not None:
            if existing == artifact:
                return existing
            raise BlackboardError("artifact_id_conflict", detail=artifact.artifact_id)

        if artifact.supersedes:
            target = self._artifacts.get(artifact.supersedes)
            if target is None:
                raise BlackboardError("artifact_supersedes_unknown", detail=artifact.supersedes)
            if target.mission_id != artifact.mission_id:
                raise BlackboardError("artifact_supersedes_cross_mission", detail=artifact.supersedes)

        stream_key = (artifact.workspace_id, artifact.mission_id) + artifact.stream_key
        stream = self._streams.setdefault(stream_key, [])
        if artifact.version == 1:
            if stream:
                raise BlackboardError("artifact_version_conflict", detail=artifact.artifact_id)
        else:
            expected = f"{artifact.kind}:{artifact.author_role}:{artifact.task_id}:{artifact.version - 1}"
            if expected not in stream:
                raise BlackboardError("artifact_version_gap", detail=artifact.artifact_id)

        self._artifacts[artifact.artifact_id] = artifact
        stream.append(f"{artifact.kind}:{artifact.author_role}:{artifact.task_id}:{artifact.version}")
        return artifact

    def read(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        kinds: Sequence[str] | None = None,
        author_role: str | None = None,
        latest_only: bool = True,
    ) -> tuple[Artifact, ...]:
        mission = _text(mission_id, name="read_mission_id", limit=128)
        workspace = _text(workspace_id, name="read_workspace_id", limit=128)
        wanted = {str(kind).strip().lower() for kind in (kinds or ())}

        candidates = [
            artifact
            for artifact in self._artifacts.values()
            if artifact.mission_id == mission
            and artifact.workspace_id == workspace
            and (not wanted or artifact.kind in wanted)
            and (author_role is None or artifact.author_role == author_role)
        ]

        if latest_only:
            latest: dict[tuple[str, str, str], Artifact] = {}
            for artifact in candidates:
                key = artifact.stream_key
                current = latest.get(key)
                if current is None or artifact.version > current.version:
                    latest[key] = artifact
            candidates = list(latest.values())

        return tuple(sorted(candidates, key=lambda item: (item.kind, item.author_role, item.version, item.artifact_id)))

    def latest(
        self, *, mission_id: str, workspace_id: str, kind: str, author_role: str, task_id: str
    ) -> Artifact | None:
        artifacts = self.read(
            mission_id=mission_id,
            workspace_id=workspace_id,
            kinds=(kind,),
            author_role=author_role,
        )
        for artifact in artifacts:
            if artifact.task_id == task_id:
                return artifact
        return None

    def history(self, *, mission_id: str, workspace_id: str) -> tuple[Artifact, ...]:
        return self.read(mission_id=mission_id, workspace_id=workspace_id, latest_only=False)

    def __len__(self) -> int:
        return len(self._artifacts)
