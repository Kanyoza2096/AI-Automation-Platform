"""The initial KDO skill library.

Every entry is bound to code that already exists in this repository:

* ``knowledge_base`` / ``knowledge.retrieve_brand_material``
* ``content_drafting`` / ``content.draft_text``
* ``content_intelligence`` / ``research.analyze``
* the deterministic ``services.director.output_eval`` module (in-process)
* the governed publish handoff (declared, never executed by the skill runtime)

Capabilities without a real binding are registered as ``DISABLED`` with an
explicit reason. They are visible for operability but never selectable.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from ..output_eval import (
    CHECKS,
    Criterion,
    EvalCase,
    EvalContractError,
    Submission,
    score_case,
)
from .contracts import (
    ADAPTER_GOVERNED_HANDOFF,
    ADAPTER_IN_PROCESS,
    ADAPTER_NATIVE,
    SIDE_EFFECT_ADVISORY,
    SIDE_EFFECT_EXTERNAL_ACTION,
    SIDE_EFFECT_EXTERNAL_READ_ONLY,
    SIDE_EFFECT_READ_ONLY,
    SkillBinding,
    SkillCompatibility,
    SkillField,
    SkillIOSchema,
    SkillManifest,
    SkillProvenance,
    TRUST_BUILTIN,
)
from .registry import SkillRegistry

BUILTIN_ACTOR = "builtin:skill-library"
_BUILTIN_CREATED_AT = "2026-12-22T00:00:00+00:00"
_IN_PROCESS_OUTPUT_EVAL = "in_process.output_eval"

# Trace of every native engine the production AdapterRegistry can register
# (``build_default_adapter_registry``). A skill is bound only when its adapter is
# real, workspace-scoped and advisory-safe. The platform-scoped Meta Engine and
# the optional internal-write System Testing engine are recorded here so their
# absence from the executable library is explicit, not an oversight.
NATIVE_ENGINE_TRACE = {
    "knowledge_base": {
        "capability": "knowledge.retrieve_brand_material",
        "adapter": "BrandKnowledgeBaseMissionAdapter",
        "scope_type": "workspace",
        "wave_executable": True,
        "reason": "brand Knowledge Base retrieval (offline, KB-only)",
    },
    "content_drafting": {
        "capability": "content.draft_text",
        "adapter": "TextOnlyContentDraftingMissionAdapter",
        "scope_type": "workspace",
        "wave_executable": True,
        "reason": "text-only draft after KB retrieval",
    },
    "content_intelligence": {
        "capability": "research.analyze",
        "adapter": "ContentIntelligenceMissionAdapter",
        "scope_type": "workspace",
        "wave_executable": True,
        "reason": "external research; excluded by KB-only constraints",
    },
    "condition_engine": {
        "capability": "calculate_brand_health",
        "adapter": "ConditionEngineMissionAdapter",
        "scope_type": "workspace",
        "wave_executable": True,
        "reason": "read-only brand-health gate over existing workspace observations",
    },
    "meta_engine": {
        "capability": "platform.health.snapshot",
        "adapter": "MetaEngineMissionAdapter",
        "scope_type": "platform",
        "wave_executable": False,
        "reason": "platform-scoped; cannot execute inside a workspace mission wave",
    },
    "kdo_system_testing": {
        "capability": "system.verify.read_only",
        "adapter": "KdoSystemTestingMissionAdapter",
        "scope_type": "workspace",
        "wave_executable": False,
        "reason": "optional internal_write engine; not registered by default",
    },
}

_CONTRIBUTION_OUTPUTS = SkillIOSchema(
    fields=(
        SkillField("summary", "string", required=True, max_length=5000),
        SkillField("findings", "array", required=False, item_type="string", max_items=24),
        SkillField("recommendations", "array", required=False, item_type="string", max_items=24),
        SkillField("evidence", "array", required=False, item_type="object", max_items=48),
        SkillField("confidence", "number", required=False, minimum=0.0, maximum=1.0),
    )
)

_DEFAULT_EVAL_CRITERIA = (
    {"criterion_id": "no_placeholders", "check": "no_placeholders", "critical": True},
    {"criterion_id": "min_words", "check": "min_words", "params": {"words": 10}},
    {"criterion_id": "max_words", "check": "max_words", "params": {"words": 4000}},
)


def _bounded_text(value: Any, name: str, *, limit: int, allow_empty: bool = False) -> str:
    text = "" if value is None else str(value).strip()
    if not text and not allow_empty:
        raise ValueError(f"output_eval_{name}_required")
    if len(text) > limit:
        raise ValueError(f"output_eval_{name}_too_long")
    return text


def _criteria_from_input(value: Any) -> tuple[Criterion, ...]:
    if value is None:
        raw = _DEFAULT_EVAL_CRITERIA
    else:
        if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
            raise ValueError("output_eval_criteria_invalid")
        raw = value
    criteria: list[Criterion] = []
    for index, item in enumerate(raw):
        if not isinstance(item, Mapping):
            raise ValueError("output_eval_criterion_invalid")
        check = str(item.get("check") or "").strip()
        if check not in CHECKS:
            raise ValueError("output_eval_check_unknown")
        params = item.get("params") or {}
        if not isinstance(params, Mapping):
            raise ValueError("output_eval_criterion_params_invalid")
        try:
            criteria.append(
                Criterion(
                    criterion_id=str(item.get("criterion_id") or f"{check}_{index}")[:64],
                    check=check,
                    params=dict(params),
                    weight=item.get("weight", 1.0),
                    critical=bool(item.get("critical", False)),
                )
            )
        except EvalContractError as exc:
            raise ValueError(f"output_eval_criterion_invalid:{exc.reason}") from exc
    if not criteria:
        raise ValueError("output_eval_criteria_required")
    return tuple(criteria)


def run_output_eval(inputs: Mapping[str, Any]) -> Mapping[str, Any]:
    """Deterministic, offline output-quality evaluation.

    This is a real implementation of the existing ``output_eval`` module. It
    scores the artifact; it never grants publishing authority and never calls a
    model or network.
    """
    if not isinstance(inputs, Mapping):
        raise ValueError("output_eval_inputs_invalid")
    content = inputs.get("content")
    if content is None:
        content = inputs.get("summary")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("output_eval_content_required")
    if len(content) > 200_000:
        raise ValueError("output_eval_content_too_large")
    metadata = inputs.get("metadata") or {}
    if not isinstance(metadata, Mapping):
        raise ValueError("output_eval_metadata_invalid")
    case_id = _bounded_text(inputs.get("case_id") or "skill-output-eval", "case_id", limit=64)
    brief = _bounded_text(inputs.get("brief") or "Evaluate the supplied artifact.", "brief", limit=4000)
    threshold = inputs.get("threshold", 0.8)
    try:
        case = EvalCase(
            case_id=case_id,
            brief=brief,
            criteria=_criteria_from_input(inputs.get("criteria")),
            threshold=threshold,
        )
        score = score_case(case, Submission(case_id=case_id, content=content, metadata=dict(metadata)))
    except EvalContractError as exc:
        raise ValueError(f"output_eval_contract_invalid:{exc.reason}") from exc
    failed = [result.criterion_id for result in score.results if not result.passed]
    critical_failed = any(result.critical and not result.passed for result in score.results)
    return {
        "score": round(float(score.score), 6),
        "passed": bool(score.passed),
        "failed_criteria": failed,
        "critical_failed": critical_failed,
        "grants_publish_authority": False,
        "authority": "advisory_only",
        "case_id": case_id,
    }


IN_PROCESS_SKILLS: Mapping[str, Callable[[Mapping[str, Any]], Mapping[str, Any]]] = {
    _IN_PROCESS_OUTPUT_EVAL: run_output_eval,
}


def _manifest(**kwargs: Any) -> SkillManifest:
    kwargs.setdefault("trust_level", TRUST_BUILTIN)
    kwargs.setdefault("workspace_id", None)
    kwargs.setdefault("provenance", SkillProvenance(
        owner="kdo-platform",
        source="builtin",
        created_at=_BUILTIN_CREATED_AT,
        reference="docs/DIRECTOR_DYNAMIC_SKILL_ECOSYSTEM.md",
    ))
    return SkillManifest(**kwargs)


def build_builtin_manifests() -> tuple[SkillManifest, ...]:
    knowledge = _manifest(
        skill_id="kdo.skill.knowledge.brand_retrieval",
        name="Brand Knowledge Base Retrieval",
        description=(
            "Retrieve bounded source material from the exact brand's KDO Knowledge Base. "
            "Offline by design: no internet research fallback is permitted."
        ),
        version="1.0.0",
        capability="knowledge.retrieve_brand_material",
        capability_tags=("knowledge", "retrieval", "brand_context"),
        task_applicability=("content.draft", "social.post", "kb_only_content"),
        inputs=SkillIOSchema(fields=(
            SkillField("brand_id", "string", required=True, max_length=128),
            SkillField("topic", "string", required=False, max_length=300),
            SkillField("max_items", "integer", required=False, minimum=1, maximum=8),
        )),
        outputs=_CONTRIBUTION_OUTPUTS,
        binding=SkillBinding(
            adapter_kind=ADAPTER_NATIVE,
            engine_id="knowledge_base",
            capability="knowledge.retrieve_brand_material",
            input_contract="kdo.skill.knowledge.brand-retrieval.input.v1",
            output_contract="kdo.director.engine-contribution.v1",
        ),
        expected_evidence=("brand_kb_source_excerpt", "knowledge_base_only"),
        produces_artifacts=("brand_knowledge",),
        side_effect_class=SIDE_EFFECT_ADVISORY,
        risk_class="LOW",
        timeout_seconds=45.0,
        max_concurrency=2,
        max_tokens=4096,
        lifecycle="ACTIVE",
    )

    drafting = _manifest(
        skill_id="kdo.skill.content.text_draft",
        name="Text Content Draft",
        description=(
            "Produce one bounded social-media text draft from a brief and brand-scoped "
            "Knowledge Base material. Never renders media, mutates content history or publishes."
        ),
        version="1.0.0",
        capability="content.draft_text",
        capability_tags=("content", "drafting", "brand_voice"),
        task_applicability=("content.draft", "social.post"),
        inputs=SkillIOSchema(fields=(
            SkillField("topic", "string", required=True, max_length=300),
            SkillField("brief", "string", required=False, max_length=3000),
            SkillField("brand_id", "string", required=True, max_length=128),
            SkillField("brand_name", "string", required=False, max_length=200),
            SkillField("brand_slug", "string", required=False, max_length=120),
            SkillField("audience", "string", required=False, max_length=800),
            SkillField("voice", "string", required=False, max_length=500),
            SkillField("platform", "string", required=False, max_length=40),
            SkillField("source_material", "string", required=False, max_length=6000),
        )),
        outputs=_CONTRIBUTION_OUTPUTS,
        binding=SkillBinding(
            adapter_kind=ADAPTER_NATIVE,
            engine_id="content_drafting",
            capability="content.draft_text",
            input_contract="kdo.skill.content.text-draft.input.v1",
            output_contract="kdo.director.engine-contribution.v1",
        ),
        expected_evidence=("draft_caption", "brand_kb_source"),
        requires_skills=("kdo.skill.knowledge.brand_retrieval@>=1.0.0,<2.0.0",),
        consumes_artifacts=("brand_knowledge",),
        produces_artifacts=("draft",),
        side_effect_class=SIDE_EFFECT_ADVISORY,
        risk_class="MEDIUM",
        timeout_seconds=120.0,
        max_concurrency=2,
        max_tokens=8192,
        lifecycle="ACTIVE",
    )

    research = _manifest(
        skill_id="kdo.skill.research.web_analysis",
        name="External Research Analysis",
        description=(
            "Read-only external research via the existing Content Intelligence engine. "
            "Excluded by default; KB-only work must use brand Knowledge Base retrieval."
        ),
        version="1.0.0",
        capability="research.analyze",
        capability_tags=("research", "analysis", "external_read"),
        task_applicability=("research", "analysis"),
        inputs=SkillIOSchema(fields=(
            SkillField("topic", "string", required=True, max_length=300),
            SkillField("context", "string", required=False, max_length=4000),
            SkillField("max_results", "integer", required=False, minimum=1, maximum=12),
            SkillField("fetch_top", "integer", required=False, minimum=0, maximum=6),
        )),
        outputs=_CONTRIBUTION_OUTPUTS,
        binding=SkillBinding(
            adapter_kind=ADAPTER_NATIVE,
            engine_id="content_intelligence",
            capability="research.analyze",
            input_contract="kdo.skill.research.web-analysis.input.v1",
            output_contract="kdo.director.engine-contribution.v1",
        ),
        expected_evidence=("external_source", "research_summary"),
        produces_artifacts=("research_brief",),
        side_effect_class=SIDE_EFFECT_EXTERNAL_READ_ONLY,
        risk_class="MEDIUM",
        timeout_seconds=75.0,
        max_concurrency=2,
        max_tokens=8192,
        lifecycle="ACTIVE",
    )

    condition = _manifest(
        skill_id="kdo.skill.condition.brand_health",
        name="Brand Health Condition Gate",
        description=(
            "Read-only brand-health snapshot from the existing Condition Engine over "
            "already-ingested, workspace-owned observations. It never invokes the "
            "Condition Engine action executor and never mutates content or publishing."
        ),
        version="1.0.0",
        capability="calculate_brand_health",
        capability_tags=("condition", "brand_health", "read_only"),
        task_applicability=("content.draft", "social.post", "brand_health"),
        inputs=SkillIOSchema(fields=(
            SkillField("brand_id", "string", required=True, max_length=128),
        )),
        outputs=_CONTRIBUTION_OUTPUTS,
        binding=SkillBinding(
            adapter_kind=ADAPTER_NATIVE,
            engine_id="condition_engine",
            capability="calculate_brand_health",
            input_contract="kdo.skill.condition.brand-health.input.v1",
            output_contract="kdo.director.engine-contribution.v1",
        ),
        expected_evidence=("condition_observation_ref",),
        produces_artifacts=("brand_health",),
        side_effect_class=SIDE_EFFECT_READ_ONLY,
        risk_class="LOW",
        timeout_seconds=20.0,
        max_concurrency=1,
        max_tokens=0,
        lifecycle="ACTIVE",
    )

    quality = _manifest(
        skill_id="kdo.skill.quality.output_eval",
        name="Deterministic Output Evaluation",
        description=(
            "Score an artifact against cheap deterministic rubric criteria using the existing "
            "output_eval module. A score is quality evidence, never publish authority."
        ),
        version="1.0.0",
        capability="quality.evaluate_output",
        capability_tags=("quality", "evaluation", "deterministic"),
        task_applicability=("content.draft", "quality_gate"),
        inputs=SkillIOSchema(fields=(
            SkillField("content", "string", required=False, max_length=20000),
            SkillField("summary", "string", required=False, max_length=5000),
            SkillField("criteria", "array", required=False, item_type="object", max_items=16),
            SkillField("threshold", "number", required=False, minimum=0.01, maximum=1.0),
            SkillField("metadata", "object", required=False),
            SkillField("case_id", "string", required=False, max_length=64),
        )),
        outputs=SkillIOSchema(fields=(
            SkillField("score", "number", required=True, minimum=0.0, maximum=1.0),
            SkillField("passed", "boolean", required=True),
            SkillField("failed_criteria", "array", required=True, item_type="string", max_items=32),
            SkillField("critical_failed", "boolean", required=True),
            SkillField("grants_publish_authority", "boolean", required=True),
        )),
        binding=SkillBinding(
            adapter_kind=ADAPTER_IN_PROCESS,
            engine_id=_IN_PROCESS_OUTPUT_EVAL,
            capability="quality.evaluate_output",
            input_contract="kdo.skill.quality.output-eval.input.v1",
            output_contract="kdo.skill.quality.output-eval.output.v1",
        ),
        expected_evidence=("quality_score",),
        consumes_artifacts=("draft",),
        produces_artifacts=("quality_report",),
        side_effect_class=SIDE_EFFECT_READ_ONLY,
        risk_class="LOW",
        timeout_seconds=15.0,
        max_concurrency=4,
        max_tokens=0,
        lifecycle="ACTIVE",
    )

    publish = _manifest(
        skill_id="kdo.skill.publish.handoff",
        name="Governed Publication Handoff",
        description=(
            "Declares the existing governed publish handoff. The skill runtime never executes "
            "this; the Action Kernel and approval policy own publication authority."
        ),
        version="1.0.0",
        capability="publish.handoff",
        capability_tags=("publish", "handoff", "governed"),
        task_applicability=("social.post", "publish"),
        inputs=SkillIOSchema(fields=(
            SkillField("brand_id", "string", required=True, max_length=128),
            SkillField("draft_ref", "string", required=True, max_length=500),
        )),
        outputs=SkillIOSchema(fields=(
            SkillField("receipt_ref", "string", required=True, max_length=500),
        )),
        binding=SkillBinding(
            adapter_kind=ADAPTER_GOVERNED_HANDOFF,
            engine_id="action_kernel",
            capability="publish.handoff",
            input_contract="kdo.skill.publish.handoff.input.v1",
            output_contract="kdo.skill.publish.handoff.output.v1",
            handoff_path="/missions/{mission_id}/orchestration/publish/handoff",
        ),
        expected_evidence=("publication_receipt",),
        consumes_artifacts=("draft",),
        produces_artifacts=("publication_receipt",),
        side_effect_class=SIDE_EFFECT_EXTERNAL_ACTION,
        risk_class="HIGH",
        advisory_only=False,
        timeout_seconds=120.0,
        max_concurrency=1,
        max_tokens=0,
        lifecycle="ACTIVE",
    )

    disabled = (
        _manifest(
            skill_id="kdo.skill.diagnostics.mission_health",
            name="Mission Health Diagnostics",
            description=(
                "Mission health is implemented as a runtime projection, not yet as a bound native "
                "adapter. Registered DISABLED so it cannot be selected or fabricated."
            ),
            version="1.0.0",
            capability="diagnostics.mission_health",
            capability_tags=("diagnostics", "health"),
            task_applicability=("diagnostics",),
            inputs=SkillIOSchema(fields=(SkillField("mission_id", "string", required=True, max_length=128),)),
            outputs=_CONTRIBUTION_OUTPUTS,
            binding=SkillBinding(
                adapter_kind=ADAPTER_NATIVE,
                engine_id="unbound.mission_health",
                capability="diagnostics.mission_health",
                input_contract="kdo.skill.diagnostics.mission-health.input.v1",
                output_contract="kdo.director.engine-contribution.v1",
            ),
            expected_evidence=("mission_health_projection",),
            side_effect_class=SIDE_EFFECT_READ_ONLY,
            risk_class="LOW",
            lifecycle="DISABLED",
        ),
        _manifest(
            skill_id="kdo.skill.recovery.analyze",
            name="Safe Recovery Analysis",
            description=(
                "Recovery analysis is implemented as runtime policy, not yet as a bound native "
                "adapter. Registered DISABLED; it never auto-retries an uncertain wave."
            ),
            version="1.0.0",
            capability="recovery.analyze",
            capability_tags=("recovery", "analysis"),
            task_applicability=("recovery",),
            inputs=SkillIOSchema(fields=(SkillField("mission_id", "string", required=True, max_length=128),)),
            outputs=_CONTRIBUTION_OUTPUTS,
            binding=SkillBinding(
                adapter_kind=ADAPTER_NATIVE,
                engine_id="unbound.recovery",
                capability="recovery.analyze",
                input_contract="kdo.skill.recovery.analyze.input.v1",
                output_contract="kdo.director.engine-contribution.v1",
            ),
            expected_evidence=("recovery_plan",),
            side_effect_class=SIDE_EFFECT_ADVISORY,
            risk_class="LOW",
            lifecycle="DISABLED",
        ),
        _manifest(
            skill_id="kdo.skill.verification.independent_review",
            name="Independent Review (Verification Boundary)",
            description=(
                "Verification is not a skill. WP-04 requires a canonical evidence source plus an "
                "independent signed verifier; an agent reviewer can never mark a task PASS. "
                "Registered DISABLED to keep that boundary explicit."
            ),
            version="1.0.0",
            capability="verification.independent",
            capability_tags=("verification", "review"),
            task_applicability=("verification",),
            inputs=SkillIOSchema(fields=(SkillField("artifact_ref", "string", required=True, max_length=500),)),
            outputs=_CONTRIBUTION_OUTPUTS,
            binding=SkillBinding(
                adapter_kind=ADAPTER_IN_PROCESS,
                engine_id="unbound.verification",
                capability="verification.independent",
                input_contract="kdo.skill.verification.independent-review.input.v1",
                output_contract="kdo.director.engine-contribution.v1",
            ),
            expected_evidence=("independent_verification_record",),
            side_effect_class=SIDE_EFFECT_ADVISORY,
            risk_class="HIGH",
            lifecycle="DISABLED",
        ),
        _manifest(
            skill_id="kdo.skill.platform.health_snapshot",
            name="Platform Health Snapshot (Meta Engine)",
            description=(
                "Meta Engine health is platform-scoped. A workspace mission wave cannot execute a "
                "platform contribution without breaking workspace isolation, so this skill is "
                "registered DISABLED rather than fabricated as a workspace capability."
            ),
            version="1.0.0",
            capability="platform.health.snapshot",
            capability_tags=("platform", "health", "meta_engine"),
            task_applicability=("platform_health",),
            inputs=SkillIOSchema(fields=()),
            outputs=_CONTRIBUTION_OUTPUTS,
            binding=SkillBinding(
                adapter_kind=ADAPTER_NATIVE,
                engine_id="meta_engine",
                capability="platform.health.snapshot",
                input_contract="kdo.skill.platform.health-snapshot.input.v1",
                output_contract="kdo.director.engine-contribution.v1",
            ),
            expected_evidence=("platform_health_snapshot",),
            side_effect_class=SIDE_EFFECT_READ_ONLY,
            risk_class="MEDIUM",
            lifecycle="DISABLED",
        ),
        _manifest(
            skill_id="kdo.skill.testing.system_verify",
            name="System Verification (System Testing Engine)",
            description=(
                "The System Testing engine is optional and classified internal_write; it is not "
                "registered by the default adapter registry and is never a wave capability. "
                "Registered DISABLED so it cannot be selected or fabricated."
            ),
            version="1.0.0",
            capability="system.verify.read_only",
            capability_tags=("testing", "verification"),
            task_applicability=("system_testing",),
            inputs=SkillIOSchema(fields=()),
            outputs=_CONTRIBUTION_OUTPUTS,
            binding=SkillBinding(
                adapter_kind=ADAPTER_NATIVE,
                engine_id="kdo_system_testing",
                capability="system.verify.read_only",
                input_contract="kdo.skill.testing.system-verify.input.v1",
                output_contract="kdo.director.engine-contribution.v1",
            ),
            expected_evidence=("system_verification_record",),
            side_effect_class=SIDE_EFFECT_READ_ONLY,
            risk_class="MEDIUM",
            lifecycle="DISABLED",
        ),
    )
    return (knowledge, drafting, research, condition, quality, publish, *disabled)


def build_default_skill_registry(
    *,
    store: Any | None = None,
    runtime_version: str = "1.0.0",
    allow_third_party_execution: bool = False,
) -> SkillRegistry:
    registry = SkillRegistry(
        runtime_version=runtime_version,
        allow_third_party_execution=allow_third_party_execution,
        store=store,
    )
    for manifest in build_builtin_manifests():
        registry.register(manifest, actor_id=BUILTIN_ACTOR, builtin=True)
    return registry


def in_process_engine_ids() -> tuple[str, ...]:
    return tuple(sorted(IN_PROCESS_SKILLS))


__all__ = [
    "BUILTIN_ACTOR",
    "IN_PROCESS_SKILLS",
    "build_builtin_manifests",
    "build_default_skill_registry",
    "in_process_engine_ids",
    "run_output_eval",
]
