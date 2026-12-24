"""Shared helpers for Director Dynamic Skill Ecosystem tests.

These are real objects, not mocks: the fake adapter registry implements the same
``describe`` / ``invoke`` boundary as ``AdapterRegistry`` and returns real
``EngineContribution`` values. The skill registry, planner, executor and ledger
are exercised end to end.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping

from services.director.orchestration.contracts import EngineContribution
from services.director.skills.contracts import (
    ADAPTER_NATIVE,
    SIDE_EFFECT_READ_ONLY,
    SkillBinding,
    SkillCompatibility,
    SkillField,
    SkillIOSchema,
    SkillManifest,
    SkillProvenance,
    TRUST_TENANT,
    TRUST_THIRD_PARTY,
)


def _provenance(source: str) -> SkillProvenance:
    return SkillProvenance(
        owner="tenant-owner",
        source=source,
        created_at="2026-12-22T00:00:00+00:00",
        reference="tests/skill_support.py",
    )


def tenant_manifest(
    *,
    skill_id: str = "tenant.skill.test",
    version: str = "1.0.0",
    capability: str = "test.run",
    lifecycle: str = "VALIDATED",
    trust_level: str = TRUST_TENANT,
    workspace_id: str = "ws-a",
    engine_id: str = "fake_engine",
    adapter_kind: str = ADAPTER_NATIVE,
    side_effect_class: str = SIDE_EFFECT_READ_ONLY,
    advisory_only: bool = True,
    consumes: tuple[str, ...] = (),
    produces: tuple[str, ...] = (),
    requires: tuple[str, ...] = (),
    fallbacks: tuple[str, ...] = (),
    timeout_seconds: float = 10.0,
    inputs: SkillIOSchema | None = None,
    outputs: SkillIOSchema | None = None,
    compatibility: SkillCompatibility | None = None,
) -> SkillManifest:
    source = "third_party" if trust_level == TRUST_THIRD_PARTY else "tenant"
    return SkillManifest(
        skill_id=skill_id,
        name=skill_id.replace(".", " ").title(),
        description="Test skill bound to a real test adapter.",
        version=version,
        capability=capability,
        capability_tags=("test",),
        task_applicability=("test",),
        inputs=inputs or SkillIOSchema(fields=(SkillField("content", "string", required=False, max_length=20000),)),
        outputs=outputs or SkillIOSchema(fields=(SkillField("summary", "string", required=True, max_length=5000),)),
        binding=SkillBinding(
            adapter_kind=adapter_kind,
            engine_id=engine_id,
            capability=capability,
            input_contract="test.input.v1",
            output_contract="test.output.v1",
        ),
        expected_evidence=("test_evidence",),
        provenance=_provenance(source),
        trust_level=trust_level,
        side_effect_class=side_effect_class,
        risk_class="LOW",
        workspace_id=workspace_id,
        requires_skills=requires,
        fallback_skill_ids=fallbacks,
        consumes_artifacts=consumes,
        produces_artifacts=produces,
        timeout_seconds=timeout_seconds,
        lifecycle=lifecycle,
        advisory_only=advisory_only,
        compatibility=compatibility or SkillCompatibility(),
    )


def in_process_skill(content: Mapping[str, Any]) -> Mapping[str, Any]:
    text = str(content.get("content") or content.get("summary") or "").strip()
    if not text:
        raise ValueError("test_in_process_content_required")
    return {"summary": f"processed:{text[:40]}", "length": len(text)}


class FakeAdapter:
    def __init__(
        self,
        engine_id: str,
        capability: str,
        *,
        status: str = "completed",
        summary: str | None = None,
        raise_error: Exception | None = None,
        authority: str = "none",
        delay_seconds: float = 0.0,
    ) -> None:
        self.engine_id = engine_id
        self.capabilities = frozenset({capability})
        self.max_concurrency = 2
        self.timeout_seconds = 5.0
        self.status = status
        self.summary = summary or f"native:{engine_id}:{capability}"
        self.raise_error = raise_error
        self.authority = authority
        self.delay_seconds = delay_seconds
        self.calls = 0

    async def invoke(self, context: Any) -> EngineContribution:
        import asyncio

        self.calls += 1
        if self.delay_seconds:
            await asyncio.sleep(self.delay_seconds)
        if self.raise_error is not None:
            raise self.raise_error
        now = datetime.now(timezone.utc)
        return EngineContribution(
            engine_id=self.engine_id,
            capability=context.capability,
            task_id=context.task_id,
            mission_id=context.mission_id,
            workspace_id=context.workspace_id,
            status=self.status,
            summary=self.summary,
            findings=("finding",),
            evidence=({"ref": f"fake:{self.engine_id}:{context.task_id}"},),
            confidence=0.8,
            correlation_id=context.correlation_id,
            started_at=now,
            finished_at=now,
            authority=self.authority,
            side_effect_class="read_only",
        )


class FakeAdapterRegistry:
    def __init__(self, adapters: list[FakeAdapter] | None = None) -> None:
        self._adapters = {item.engine_id: item for item in (adapters or [])}

    def add(self, adapter: FakeAdapter) -> None:
        self._adapters[adapter.engine_id] = adapter

    def describe(self) -> list[dict[str, Any]]:
        return [
            {
                "engine_id": item.engine_id,
                "capabilities": sorted(item.capabilities),
                "max_concurrency": item.max_concurrency,
                "timeout_seconds": item.timeout_seconds,
                "scope_type": "workspace",
                "authority": "none",
            }
            for item in sorted(self._adapters.values(), key=lambda value: value.engine_id)
        ]

    async def invoke(self, engine_id: str, context: Any) -> EngineContribution:
        if engine_id not in self._adapters:
            raise KeyError(f"native_engine_adapter_unavailable:{engine_id}")
        return await self._adapters[engine_id].invoke(context)


__all__ = [
    "FakeAdapter",
    "FakeAdapterRegistry",
    "in_process_skill",
    "tenant_manifest",
]
