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
    from .contracts import SkillConstraints, SkillContractError, SkillRequirement
    from .execution import SkillExecutionBlocked, SkillExecutionError
    from .service import SkillServiceError, build_skill_service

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


__all__ = ["register_skill_routes"]
