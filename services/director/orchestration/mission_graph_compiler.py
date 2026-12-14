"""Deterministic compiler for advisory Director mission graphs.

The compiler turns already-validated strategic-plan steps into a versioned graph
contract. It reads only the bounded capability/evidence snapshot supplied by
Director. It does not create tasks, admit missions, invoke handlers, or grant
execution authority.
"""
from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from typing import Any, Mapping, Sequence


GRAPH_SCHEMA = "kdo.director.mission-graph.v1"


class MissionGraphCompilationError(ValueError):
    """A proposed mission graph could not be compiled safely."""


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _canonical_hash(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _bounded_evidence_ids(context: Mapping[str, Any]) -> set[str]:
    # Reuse the exact prompt-safe evidence projection used by plan validation.
    from .planning import _planner_context

    bounded = _planner_context(context)
    evidence = bounded.get("evidence", {})
    refs = evidence.get("reference_ids", []) if isinstance(evidence, Mapping) else []
    if not isinstance(refs, list):
        return set()
    return {item for item in refs if isinstance(item, str) and item.strip()}


def _topological_layers(
    node_ids: list[str], dependencies: Mapping[str, set[str]]
) -> list[list[str]]:
    remaining = {node: set(dependencies[node]) for node in node_ids}
    layers: list[list[str]] = []
    emitted: set[str] = set()
    while remaining:
        ready = [node for node in node_ids if node in remaining and remaining[node] <= emitted]
        if not ready:
            raise MissionGraphCompilationError("mission_graph_dependency_cycle")
        layers.append(ready)
        emitted.update(ready)
        for node in ready:
            remaining.pop(node)
    return layers


def compile_mission_graph(
    *,
    plan_id: str,
    steps: Sequence[Mapping[str, Any]],
    context: Mapping[str, Any],
    source_context_fingerprint: str,
) -> dict[str, Any]:
    """Compile a bounded, read-only, advisory graph from validated plan steps."""
    if not _text(plan_id) or len(plan_id) > 100:
        raise MissionGraphCompilationError("mission_graph_plan_id_invalid")
    if not isinstance(context, Mapping) or context.get("schema_version") != "kdo.director.strategic-context.v1":
        raise MissionGraphCompilationError("mission_graph_context_invalid")
    if context.get("authority") != "none":
        raise MissionGraphCompilationError("mission_graph_context_authority_invalid")
    if (not isinstance(source_context_fingerprint, str) or len(source_context_fingerprint) != 64
            or any(char not in "0123456789abcdef" for char in source_context_fingerprint)):
        raise MissionGraphCompilationError("mission_graph_context_fingerprint_invalid")
    if not isinstance(steps, (list, tuple)) or not 2 <= len(steps) <= 6:
        raise MissionGraphCompilationError("mission_graph_step_count_invalid")

    capability_context = context.get("capabilities")
    catalogue = capability_context.get("items") if isinstance(capability_context, Mapping) else None
    if not isinstance(catalogue, list):
        raise MissionGraphCompilationError("mission_graph_capability_catalogue_invalid")

    capabilities: dict[str, Mapping[str, Any]] = {}
    for item in catalogue:
        if not isinstance(item, Mapping):
            continue
        name = _text(item.get("name"))
        if not name:
            continue
        if name in capabilities:
            raise MissionGraphCompilationError("mission_graph_duplicate_capability")
        capabilities[name] = item

    step_by_id: dict[str, Mapping[str, Any]] = {}
    dependencies: dict[str, set[str]] = {}
    for step in steps:
        if not isinstance(step, Mapping):
            raise MissionGraphCompilationError("mission_graph_step_invalid")
        step_id = _text(step.get("step_id"))
        if not step_id or len(step_id) > 100 or step_id in step_by_id:
            raise MissionGraphCompilationError("mission_graph_step_id_invalid")
        raw_dependencies = step.get("depends_on", [])
        if not isinstance(raw_dependencies, (list, tuple)) or any(
            not isinstance(value, str) or not value.strip() for value in raw_dependencies
        ):
            raise MissionGraphCompilationError("mission_graph_dependencies_invalid")
        dependencies[step_id] = {value.strip() for value in raw_dependencies}
        if len(dependencies[step_id]) != len(raw_dependencies):
            raise MissionGraphCompilationError("mission_graph_duplicate_dependency")
        step_by_id[step_id] = step

    known_ids = set(step_by_id)
    for step_id, deps in dependencies.items():
        if step_id in deps or not deps.issubset(known_ids):
            raise MissionGraphCompilationError("mission_graph_dependency_reference_invalid")

    layers = _topological_layers(list(step_by_id), dependencies)
    valid_evidence = _bounded_evidence_ids(context)
    nodes: list[dict[str, Any]] = []
    unresolved_capabilities: list[str] = []
    evidence_gaps: list[str] = []

    for step_id, step in step_by_id.items():
        capability_name = _text(step.get("capability"))
        capability = capabilities.get(capability_name)
        if capability is None:
            raise MissionGraphCompilationError("mission_graph_unknown_capability")
        sector = _text(step.get("sector"))
        if not sector or sector != _text(capability.get("sector")):
            raise MissionGraphCompilationError("mission_graph_capability_sector_mismatch")

        refs = step.get("evidence_refs", [])
        if not isinstance(refs, (list, tuple)) or any(
            not isinstance(value, str) or not value.strip() for value in refs
        ):
            raise MissionGraphCompilationError("mission_graph_evidence_refs_invalid")
        normalized_refs = [value.strip() for value in refs]
        if len(normalized_refs) != len(set(normalized_refs)) or not set(normalized_refs).issubset(valid_evidence):
            raise MissionGraphCompilationError("mission_graph_unknown_evidence")

        enabled = capability.get("enabled") is True
        handler_bound = capability.get("handler_bound") is True
        proposal_capable = capability.get("proposal_capable") is True
        capability_ready = enabled and handler_bound and proposal_capable
        if not capability_ready:
            unresolved_capabilities.append(capability_name)

        deliverables = step.get("deliverables")
        criteria = step.get("acceptance_criteria")
        verification_method = _text(step.get("verification_method"))
        if not isinstance(deliverables, (list, tuple)) or not deliverables or any(
            not isinstance(value, str) or not value.strip() for value in deliverables
        ):
            raise MissionGraphCompilationError("mission_graph_deliverables_invalid")
        if not isinstance(criteria, (list, tuple)) or not criteria or any(
            not isinstance(value, str) or not value.strip() for value in criteria
        ):
            raise MissionGraphCompilationError("mission_graph_acceptance_criteria_invalid")
        if not verification_method:
            raise MissionGraphCompilationError("mission_graph_verification_method_missing")

        evidence_requirements = []
        for index, deliverable in enumerate(deliverables):
            requirement_id = f"evidence:{step_id}:{index + 1}"
            evidence_requirements.append({
                "requirement_id": requirement_id,
                "kind": "deliverable_verification",
                "description": deliverable.strip(),
                "verification_method": verification_method,
                "acceptance_criteria": [value.strip() for value in criteria],
                "required": True,
                "satisfied_by": None,
                "status": "pending",
            })
            evidence_gaps.append(requirement_id)

        nodes.append({
            "node_id": step_id,
            "capability": capability_name,
            "sector": sector,
            "objective": _text(step.get("objective")),
            "target": _text(step.get("target")),
            "depends_on": sorted(dependencies[step_id]),
            "acceptance_criteria": [value.strip() for value in criteria],
            "deliverables": [value.strip() for value in deliverables],
            "verification_method": verification_method,
            "capability_binding": {
                "registry_name": capability_name,
                "sector": sector,
                "enabled": enabled,
                "handler_bound": handler_bound,
                "proposal_capable": proposal_capable,
                "authority": _text(capability.get("authority")) or "unknown",
                "risk": _text(capability.get("risk")) or "unknown",
                "snapshot_only": True,
            },
            "capability_disposition": (
                "candidate_for_later_governed_review"
                if capability_ready and proposal_capable
                else "blocked_capability_not_ready"
            ),
            "source_evidence_refs": normalized_refs,
            "evidence_requirements": evidence_requirements,
            "evidence_status": "referenced" if normalized_refs else "evidence_pending",
            "authority": "none",
        })

    edges = [
        {"from": prerequisite, "to": dependent}
        for dependent in step_by_id
        for prerequisite in sorted(dependencies[dependent])
    ]
    scope = context.get("scope") if isinstance(context.get("scope"), Mapping) else {}
    capability_snapshot = [
        {
            "name": name,
            "sector": _text(item.get("sector")),
            "enabled": item.get("enabled") is True,
            "handler_bound": item.get("handler_bound") is True,
            "proposal_capable": item.get("proposal_capable") is True,
            "authority": _text(item.get("authority")) or "unknown",
            "risk": _text(item.get("risk")) or "unknown",
        }
        for name, item in sorted(capabilities.items())
        if name in {node["capability"] for node in nodes}
    ]
    graph = {
        "schema_version": GRAPH_SCHEMA,
        "graph_id": "",
        "plan_id": plan_id,
        "scope": {
            "type": _text(scope.get("type")) or "platform",
            "workspace_id": _text(scope.get("workspace_id")) or None,
        },
        "source_context_fingerprint": source_context_fingerprint,
        "capability_registry_fingerprint": _canonical_hash(capability_snapshot),
        "nodes": nodes,
        "edges": edges,
        "topological_layers": layers,
        "node_count": len(nodes),
        "edge_count": len(edges),
        "capabilities_not_ready": sorted(set(unresolved_capabilities)),
        "evidence_requirements_pending": evidence_gaps,
        "compilation_status": "compiled",
        "review_readiness": (
            "blocked_capability_not_ready" if unresolved_capabilities
            else "evidence_pending"
        ),
        "advisory_only": True,
        "authority": "none",
        "task_creation_permitted": False,
        "mission_admission_permitted": False,
        "execution_permitted": False,
    }
    graph["graph_id"] = "mgraph_" + _canonical_hash({
        key: value for key, value in graph.items() if key not in {"graph_id", "graph_fingerprint"}
    })[:20]
    graph["graph_fingerprint"] = _canonical_hash({
        key: value for key, value in graph.items() if key != "graph_fingerprint"
    })
    return graph


def verify_mission_graph(
    graph: Any,
    *,
    plan_id: str,
    steps: Sequence[Mapping[str, Any]],
    context: Mapping[str, Any],
    source_context_fingerprint: str,
) -> list[str]:
    """Recompile against fresh context and return fail-closed contract errors."""
    if not isinstance(graph, Mapping):
        return ["mission_graph_missing_or_invalid"]
    try:
        expected = compile_mission_graph(
            plan_id=plan_id,
            steps=steps,
            context=context,
            source_context_fingerprint=source_context_fingerprint,
        )
    except MissionGraphCompilationError as exc:
        return [f"mission_graph_recompile_failed:{str(exc)}"]
    if graph.get("schema_version") != GRAPH_SCHEMA:
        return ["mission_graph_schema_unsupported"]
    if graph.get("authority") != "none" or graph.get("advisory_only") is not True:
        return ["mission_graph_authority_contract_violation"]
    if (
        graph.get("task_creation_permitted") is not False
        or graph.get("mission_admission_permitted") is not False
        or graph.get("execution_permitted") is not False
    ):
        return ["mission_graph_permission_contract_violation"]
    if graph != expected:
        return ["mission_graph_snapshot_or_integrity_mismatch"]
    return []


__all__ = [
    "GRAPH_SCHEMA",
    "MissionGraphCompilationError",
    "compile_mission_graph",
    "verify_mission_graph",
]
