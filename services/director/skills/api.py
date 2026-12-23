"""Authenticated, workspace-scoped Director skill ecosystem routes.

The routes only expose inspection and a bounded execution endpoint. Planning is
advisory. Execution still passes through the existing ``AdapterRegistry`` guard,
and a governed handoff step is never executed here.
"""
import logging
from typing import Any, Callable

logger = logging.getLogger("kdo.director.skills.api")


def register_skill_routes(
    app: Any,
    *,
    director: Any,
    require_auth: Callable[..., Any],
    require_workspace_mission: Callable[..., Any],
    require_human_operator: Callable[..., str],
    get_runtime: Callable[..., Any],
) -> None:
    from fastapi import HTTPException
    from pydantic import BaseModel, Field
    from starlette.requests import Request

    from .composition import SkillPlanningError
    from .contracts import (
        LIFECYCLE_TRANSITIONS,
        TRUST_BUILTIN,
        TRUST_THIRD_PARTY,
        SkillBinding,
        SkillCompatibility,
        SkillConstraints,
        SkillContractError,
        SkillField,
        SkillIOSchema,
        SkillManifest,
        SkillProvenance,
        SkillRequirement,
    )
    from .execution import SkillExecutionBlocked, SkillExecutionError
    from .registry import SkillRegistryError
    from .service import (
        SkillServiceError,
        SkillServiceValidationError,
        build_skill_service,
    )

    class SkillRequirementBody(BaseModel):
        capability: str
        necessity: str = "required"
        task_id: str = ""
        objective: str = ""
        inputs: dict[str, Any] = Field(default_factory=dict)
        evidence_refs: list[str] = Field(default_factory=list)

    class SkillConstraintsBody(BaseModel):
        knowledge_base_only: bool = True
        allow_external_research: bool = False
        max_steps: int = 8
        max_parallel: int = 4
        allowed_side_effect_classes: list[str] | None = None

    class SkillPlanBody(BaseModel):
        requirements: list[SkillRequirementBody] = Field(default_factory=list)
        constraints: SkillConstraintsBody | None = None
        budget_seconds: float = 120.0
        objective: str = ""
        task_dependencies: dict[str, list[str]] = Field(default_factory=dict)

    class SkillExecuteBody(BaseModel):
        plan_id: str
        idempotency_key: str
        correlation_id: str = ""
        objective: str = ""
        timeout_seconds: float | None = None

    class SkillFieldBody(BaseModel):
        name: str
        type: str = "string"
        required: bool = True
        description: str = ""
        enum: list[Any] = Field(default_factory=list)
        min_length: int | None = None
        max_length: int | None = None
        minimum: float | None = None
        maximum: float | None = None
        max_items: int | None = None
        item_type: str | None = None

    class SkillIOSchemaBody(BaseModel):
        fields: list[SkillFieldBody] = Field(default_factory=list)
        additional_properties: bool = True

    class SkillBindingBody(BaseModel):
        adapter_kind: str
        engine_id: str
        capability: str
        input_contract: str
        output_contract: str
        tool_ids: list[str] = Field(default_factory=list)
        handoff_path: str = ""

    class SkillProvenanceBody(BaseModel):
        owner: str
        source: str = "tenant"
        # Required so an identical registration is byte-identical and therefore
        # idempotent; the timestamp is part of the immutable version fingerprint.
        created_at: str
        reference: str = ""
        notes: str = ""

    class SkillCompatibilityBody(BaseModel):
        min_runtime: str = "1.0.0"
        max_runtime: str = "1.99.99"

    class SkillRegisterBody(BaseModel):
        skill_id: str
        name: str
        description: str
        version: str
        capability: str
        capability_tags: list[str] = Field(default_factory=list)
        task_applicability: list[str] = Field(default_factory=list)
        inputs: SkillIOSchemaBody = Field(default_factory=SkillIOSchemaBody)
        outputs: SkillIOSchemaBody = Field(default_factory=SkillIOSchemaBody)
        binding: SkillBindingBody
        expected_evidence: list[str] = Field(default_factory=list)
        provenance: SkillProvenanceBody
        trust_level: str = "tenant_verified"
        side_effect_class: str = "advisory_only"
        risk_class: str = "LOW"
        requires_skills: list[str] = Field(default_factory=list)
        fallback_skill_ids: list[str] = Field(default_factory=list)
        consumes_artifacts: list[str] = Field(default_factory=list)
        produces_artifacts: list[str] = Field(default_factory=list)
        timeout_seconds: float = 60.0
        max_concurrency: int = 1
        max_tokens: int = 4096
        compatibility: SkillCompatibilityBody = Field(default_factory=SkillCompatibilityBody)
        lifecycle: str = "DRAFT"
        advisory_only: bool = True

    class SkillTransitionBody(BaseModel):
        version: str
        target: str
        reason: str = ""

    def _registry_http_error(exc: SkillRegistryError):
        reason = str(getattr(exc, "reason", "") or "skill_registry_error")
        if reason in {
            "tenant_cannot_register_global_builtin",
            "builtin_lifecycle_platform_operator_required",
            "third_party_skill_execution_disabled",
            "unverified_skill_cannot_activate",
        }:
            return HTTPException(403, reason)
        if reason == "skill_version_not_found":
            return HTTPException(404, reason)
        if reason in {
            "tenant_registration_workspace_required",
            "tenant_registration_workspace_mismatch",
            "skill_registration_actor_required",
            "skill_transition_actor_required",
            "skill_transition_reason_required",
            "tenant_registration_must_start_draft_or_validated",
            "builtin_registration_cannot_be_workspace_scoped",
            "builtin_registration_requires_global_builtin_manifest",
            "builtin_registration_lifecycle_invalid",
            "skill_runtime_incompatible",
        }:
            return HTTPException(422, reason)
        return HTTPException(409, reason)

    def _io_schema(body: SkillIOSchemaBody) -> SkillIOSchema:
        return SkillIOSchema(
            fields=tuple(
                SkillField(
                    name=item.name,
                    type=item.type,
                    required=item.required,
                    description=item.description,
                    enum=tuple(item.enum) if item.enum else (),
                    min_length=item.min_length,
                    max_length=item.max_length,
                    minimum=item.minimum,
                    maximum=item.maximum,
                    max_items=item.max_items,
                    item_type=item.item_type,
                )
                for item in body.fields
            ),
            additional_properties=body.additional_properties,
        )

    def _manifest_from_body(body: SkillRegisterBody, workspace_id: str) -> SkillManifest:
        """Build a tenant manifest bound to the authenticated workspace.

        The body can never choose the workspace, the trust source, or a builtin
        provenance: those are derived here so a tenant registration cannot claim
        global scope or platform trust.
        """
        trust = str(body.trust_level or "").strip()
        source = "third_party" if trust == TRUST_THIRD_PARTY else "tenant"
        created_at = str(body.provenance.created_at or "").strip()
        return SkillManifest(
            skill_id=body.skill_id,
            name=body.name,
            description=body.description,
            version=body.version,
            capability=body.capability,
            capability_tags=tuple(body.capability_tags),
            task_applicability=tuple(body.task_applicability),
            inputs=_io_schema(body.inputs),
            outputs=_io_schema(body.outputs),
            binding=SkillBinding(
                adapter_kind=body.binding.adapter_kind,
                engine_id=body.binding.engine_id,
                capability=body.binding.capability,
                input_contract=body.binding.input_contract,
                output_contract=body.binding.output_contract,
                tool_ids=tuple(body.binding.tool_ids),
                handoff_path=body.binding.handoff_path,
            ),
            expected_evidence=tuple(body.expected_evidence),
            provenance=SkillProvenance(
                owner=body.provenance.owner,
                source=source,
                created_at=created_at,
                reference=body.provenance.reference,
                notes=body.provenance.notes,
            ),
            trust_level=trust,
            side_effect_class=body.side_effect_class,
            risk_class=body.risk_class,
            workspace_id=workspace_id,
            requires_skills=tuple(body.requires_skills),
            fallback_skill_ids=tuple(body.fallback_skill_ids),
            consumes_artifacts=tuple(body.consumes_artifacts),
            produces_artifacts=tuple(body.produces_artifacts),
            timeout_seconds=body.timeout_seconds,
            max_concurrency=body.max_concurrency,
            max_tokens=body.max_tokens,
            compatibility=SkillCompatibility(
                min_runtime=body.compatibility.min_runtime,
                max_runtime=body.compatibility.max_runtime,
            ),
            lifecycle="DRAFT",
            advisory_only=body.advisory_only,
        )

    def _attach_live_adapters(service: Any) -> None:
        try:
            runtime = get_runtime()
        except HTTPException:
            return
        service.attach_adapter_registry(getattr(runtime, "adapters", None))

    def _constraints(body: SkillConstraintsBody | None) -> SkillConstraints:
        if body is None:
            return SkillConstraints()
        payload: dict[str, Any] = {
            "knowledge_base_only": body.knowledge_base_only,
            "allow_external_research": body.allow_external_research,
            "max_steps": body.max_steps,
            "max_parallel": body.max_parallel,
        }
        if body.allowed_side_effect_classes is not None:
            payload["allowed_side_effect_classes"] = tuple(body.allowed_side_effect_classes)
        return SkillConstraints(**payload)

    def _service(*, require_runtime: bool = False):
        cached = getattr(app.state, "director_skill_service", None)
        if cached is not None:
            return cached
        adapter_registry = None
        try:
            runtime = get_runtime()
            adapter_registry = getattr(runtime, "adapters", None)
        except HTTPException:
            if require_runtime:
                raise
            adapter_registry = None
        service = build_skill_service(
            director_store=getattr(director, "store", None),
            adapter_registry=adapter_registry,
        )
        app.state.director_skill_service = service
        return service

    async def _assert_mission_scope(mission_id: str, workspace_id: str) -> None:
        from ..orchestration.runtime import MissionRuntimeNotFound

        runtime = get_runtime()
        try:
            await runtime.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        except MissionRuntimeNotFound as exc:
            raise HTTPException(404, "Mission not found in this workspace") from exc
        except (KeyError, ValueError) as exc:
            raise HTTPException(404, "Mission not found in this workspace") from exc

    def _envelope(
        mission_id: str,
        workspace_id: str,
        service: Any,
        *,
        probe_persistence: bool = False,
        **extra: Any,
    ) -> dict[str, Any]:
        payload = {
            "accepted": True,
            "mission_id": mission_id,
            "workspace_id": workspace_id,
            "durable": service.durable,
            "durable_verified": service.durable_verified,
            "persistence": service.persistence_health(
                probe_workspace_id=workspace_id if probe_persistence else None
            ),
            "authority": "advisory_only",
            "execution_authority_granted": False,
            "publish_permitted": False,
        }
        payload.update(extra)
        return payload

    @app.get("/missions/{mission_id}/orchestration/skills/catalog")
    async def list_skill_catalog(
        mission_id: str,
        request: Request,
        lifecycle: str | None = None,
        capability: str | None = None,
        probe_persistence: bool = False,
    ):
        await require_auth(request, None)
        workspace_id = await require_workspace_mission(request)
        service = _service()
        skills = service.catalog(workspace_id, lifecycle=lifecycle, capability=capability)
        return _envelope(
            mission_id,
            workspace_id,
            service,
            probe_persistence=probe_persistence,
            catalogue_fingerprint=service.catalogue_fingerprint(workspace_id),
            skills=[item.to_operator_view(include_schemas=False) for item in skills],
        )

    @app.get("/missions/{mission_id}/orchestration/skills/catalog/{skill_id}")
    async def describe_skill(
        mission_id: str,
        skill_id: str,
        request: Request,
        version: str | None = None,
    ):
        await require_auth(request, None)
        workspace_id = await require_workspace_mission(request)
        service = _service()
        manifest = service.describe(workspace_id, skill_id, version=version)
        if manifest is None:
            raise HTTPException(404, "Skill not found in this workspace")
        return _envelope(
            mission_id,
            workspace_id,
            service,
            skill=manifest.to_operator_view(include_schemas=True),
        )

    @app.post("/missions/{mission_id}/orchestration/skills/plan")
    async def plan_mission_skills(mission_id: str, body: SkillPlanBody, request: Request):
        await require_auth(request, None)
        workspace_id = await require_workspace_mission(request)
        service = _service(require_runtime=True)
        runtime = get_runtime()
        await _assert_mission_scope(mission_id, workspace_id)
        if not body.requirements:
            raise HTTPException(422, "At least one skill requirement is required")
        requirements = [
            SkillRequirement(
                capability=item.capability,
                necessity=item.necessity,
                task_id=item.task_id,
                objective=item.objective,
                inputs=item.inputs,
                evidence_refs=tuple(item.evidence_refs),
            )
            for item in body.requirements
        ]
        try:
            plan = service.plan(
                mission_id=mission_id,
                workspace_id=workspace_id,
                requirements=requirements,
                constraints=_constraints(body.constraints),
                budget_seconds=body.budget_seconds,
                objective=body.objective,
                task_dependencies=body.task_dependencies,
                adapter_registry=getattr(runtime, "adapters", None),
            )
        except (SkillContractError, ValueError) as exc:
            raise HTTPException(422, str(exc)[:200]) from exc
        except SkillPlanningError as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except SkillServiceError as exc:
            raise HTTPException(409, exc.reason) from exc
        except PermissionError as exc:
            raise HTTPException(403, str(exc)[:200]) from exc
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 - bounded API error
            logger.warning("director_skill_plan_failed", exc_info=True)
            raise HTTPException(503, "Skill planning is temporarily unavailable") from exc
        return _envelope(
            mission_id,
            workspace_id,
            service,
            plan=plan.to_operator_view(),
        )

    @app.get("/missions/{mission_id}/orchestration/skills/plans/{plan_id}")
    async def get_skill_plan(mission_id: str, plan_id: str, request: Request):
        await require_auth(request, None)
        workspace_id = await require_workspace_mission(request)
        service = _service()
        view = service.plan_view(workspace_id, plan_id)
        if view is None:
            raise HTTPException(404, "Skill plan not found in this workspace")
        return _envelope(mission_id, workspace_id, service, plan=view)

    @app.post("/missions/{mission_id}/orchestration/skills/execute")
    async def execute_skill_plan(mission_id: str, body: SkillExecuteBody, request: Request):
        await require_auth(request, None, write=True)
        workspace_id = await require_workspace_mission(request)
        actor_id = require_human_operator(request, workspace_id)
        service = _service(require_runtime=True)
        await _assert_mission_scope(mission_id, workspace_id)
        plan = service.get_plan(workspace_id, body.plan_id)
        if plan is None:
            raise HTTPException(404, "Skill plan not found in this workspace")
        if not hasattr(plan, "steps"):
            raise HTTPException(409, "Skill plan is persisted for inspection only; re-plan before execution")
        runtime = get_runtime()
        service.attach_adapter_registry(getattr(runtime, "adapters", None))
        try:
            record = await service.execute(
                plan,
                actor_id=actor_id,
                idempotency_key=body.idempotency_key,
                correlation_id=body.correlation_id,
                objective=body.objective,
                timeout_seconds=body.timeout_seconds,
            )
        except SkillExecutionBlocked as exc:
            raise HTTPException(409, {"reason": "skill_plan_blocked", "reason_codes": list(exc.reason_codes)}) from exc
        except (SkillExecutionError, SkillContractError, ValueError) as exc:
            raise HTTPException(409, str(exc)[:200]) from exc
        except PermissionError as exc:
            raise HTTPException(403, str(exc)[:200]) from exc
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 - bounded API error
            logger.warning("director_skill_execution_failed", exc_info=True)
            raise HTTPException(503, "Skill execution could not be confirmed") from exc
        return _envelope(
            mission_id,
            workspace_id,
            service,
            execution=record.to_operator_view(),
        )

    @app.get("/missions/{mission_id}/orchestration/skills/status")
    async def get_skill_status(mission_id: str, request: Request, plan_id: str):
        await require_auth(request, None)
        workspace_id = await require_workspace_mission(request)
        service = _service()
        return _envelope(mission_id, workspace_id, service, status=service.status(workspace_id, plan_id))

    @app.get("/missions/{mission_id}/orchestration/skills/evidence")
    async def get_skill_evidence(mission_id: str, request: Request, plan_id: str):
        await require_auth(request, None)
        workspace_id = await require_workspace_mission(request)
        service = _service()
        return _envelope(mission_id, workspace_id, service, evidence=service.evidence(workspace_id, plan_id))

    @app.get("/missions/{mission_id}/orchestration/skills/gaps")
    async def get_skill_gaps(mission_id: str, request: Request, plan_id: str):
        await require_auth(request, None)
        workspace_id = await require_workspace_mission(request)
        service = _service()
        return _envelope(mission_id, workspace_id, service, gaps=list(service.gaps(workspace_id, plan_id)))

    @app.get("/missions/{mission_id}/orchestration/skills/outcomes")
    async def list_skill_outcomes(mission_id: str, request: Request, limit: int = 100):
        await require_auth(request, None)
        workspace_id = await require_workspace_mission(request)
        service = _service()
        outcomes = service.outcomes(workspace_id, limit=limit)
        return _envelope(
            mission_id,
            workspace_id,
            service,
            outcomes=[item.to_dict() for item in outcomes],
        )

    @app.get("/missions/{mission_id}/orchestration/skills/signals")
    async def list_skill_signals(mission_id: str, request: Request, limit: int = 100):
        await require_auth(request, None)
        workspace_id = await require_workspace_mission(request)
        service = _service()
        signals = service.signals(workspace_id, limit=limit)
        return _envelope(
            mission_id,
            workspace_id,
            service,
            signals=[item.to_dict() for item in signals],
            advisory_only=True,
            verified=False,
        )

    # ------------------------------------------------------------------
    # Workspace-scoped skill lifecycle management.
    #
    # These routes register a tenant skill as DRAFT, inspect it, run
    # deterministic validation, and transition lifecycle through the existing
    # registry graph. They are workspace-scoped (the mission id is not part of
    # the route) because a skill catalog belongs to a workspace, not a mission.
    # None of them admit a mission, execute a skill, or publish anything.
    # ------------------------------------------------------------------
    def _lifecycle_envelope(
        workspace_id: str,
        service: Any,
        *,
        probe_persistence: bool = False,
        **extra: Any,
    ) -> dict[str, Any]:
        payload = {
            "accepted": True,
            "workspace_id": workspace_id,
            "durable": service.durable,
            "durable_verified": service.durable_verified,
            "persistence": service.persistence_health(
                probe_workspace_id=workspace_id if probe_persistence else None
            ),
            "authority": "advisory_only",
            "execution_authority_granted": False,
            "publish_permitted": False,
        }
        payload.update(extra)
        return payload

    def _allowed_transitions(lifecycle: str) -> list[str]:
        return sorted(LIFECYCLE_TRANSITIONS.get(str(lifecycle or ""), frozenset()))

    @app.post("/workspace/skills/register")
    async def register_workspace_skill(body: SkillRegisterBody, request: Request):
        await require_auth(request, None, write=True)
        workspace_id = await require_workspace_mission(request)
        actor_id = require_human_operator(request, workspace_id)
        service = _service()

        if str(body.lifecycle or "").strip().upper() != "DRAFT":
            raise HTTPException(422, "skill_registration_must_start_draft")
        if str(body.trust_level or "").strip() == TRUST_BUILTIN:
            raise HTTPException(403, "tenant_cannot_register_global_builtin")

        try:
            manifest = _manifest_from_body(body, workspace_id)
        except SkillContractError as exc:
            raise HTTPException(422, str(exc)[:200]) from exc

        try:
            registered = service.register_draft_skill(
                manifest, workspace_id=workspace_id, actor_id=actor_id
            )
        except SkillRegistryError as exc:
            raise _registry_http_error(exc) from exc
        except SkillContractError as exc:
            raise HTTPException(422, str(exc)[:200]) from exc
        except SkillServiceError as exc:
            raise HTTPException(409, exc.reason) from exc
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 - bounded API error
            logger.warning("director_skill_registration_failed", exc_info=True)
            raise HTTPException(503, "Skill registration could not be confirmed") from exc

        return _lifecycle_envelope(
            workspace_id,
            service,
            skill=registered.to_operator_view(include_schemas=True),
            lifecycle=registered.lifecycle,
            next_allowed_transitions=_allowed_transitions(registered.lifecycle),
            fingerprint=registered.fingerprint,
        )

    @app.get("/workspace/skills/{skill_id}")
    async def inspect_workspace_skill(skill_id: str, request: Request, version: str | None = None):
        await require_auth(request, None)
        workspace_id = await require_workspace_mission(request)
        service = _service()
        manifest = service.describe(workspace_id, skill_id, version=version)
        if manifest is None:
            raise HTTPException(404, "Skill not found in this workspace")
        return _lifecycle_envelope(
            workspace_id,
            service,
            skill=manifest.to_operator_view(include_schemas=True),
            lifecycle=manifest.lifecycle,
            next_allowed_transitions=_allowed_transitions(manifest.lifecycle),
        )

    @app.post("/workspace/skills/{skill_id}/validate")
    async def validate_workspace_skill(skill_id: str, request: Request, version: str | None = None):
        await require_auth(request, None)
        workspace_id = await require_workspace_mission(request)
        service = _service()
        _attach_live_adapters(service)
        try:
            result = service.validate_skill(workspace_id, skill_id, version=version)
        except SkillServiceError as exc:
            raise HTTPException(409, exc.reason) from exc
        if result is None:
            raise HTTPException(404, "Skill not found in this workspace")
        return _lifecycle_envelope(
            workspace_id,
            service,
            validation=result.to_operator_view(),
            lifecycle=result.lifecycle,
            next_allowed_transitions=_allowed_transitions(result.lifecycle),
        )

    @app.post("/workspace/skills/{skill_id}/transition")
    async def transition_workspace_skill(
        skill_id: str, body: SkillTransitionBody, request: Request
    ):
        await require_auth(request, None, write=True)
        workspace_id = await require_workspace_mission(request)
        actor_id = require_human_operator(request, workspace_id)
        service = _service()
        _attach_live_adapters(service)

        reason = str(body.reason or "").strip()
        if not reason:
            raise HTTPException(422, "skill_transition_reason_required")
        target = str(body.target or "").strip().upper()

        try:
            manifest = service.transition_tenant_skill(
                skill_id,
                body.version,
                target,
                workspace_id=workspace_id,
                actor_id=actor_id,
                reason=reason,
            )
        except SkillServiceValidationError as exc:
            raise HTTPException(
                409,
                {
                    "reason": "skill_validation_blocked",
                    "validation": exc.result.to_operator_view(),
                },
            ) from exc
        except SkillRegistryError as exc:
            raise _registry_http_error(exc) from exc
        except SkillServiceError as exc:
            status_code = 404 if exc.reason == "skill_version_not_found" else 409
            raise HTTPException(status_code, exc.reason) from exc
        except SkillContractError as exc:
            raise HTTPException(422, str(exc)[:200]) from exc
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 - bounded API error
            logger.warning("director_skill_transition_failed", exc_info=True)
            raise HTTPException(503, "Skill transition could not be confirmed") from exc

        return _lifecycle_envelope(
            workspace_id,
            service,
            skill=manifest.to_operator_view(include_schemas=True),
            lifecycle=manifest.lifecycle,
            next_allowed_transitions=_allowed_transitions(manifest.lifecycle),
            transition={"target": target, "actor_id": actor_id, "reason": reason[:500]},
        )


__all__ = ["register_skill_routes"]
