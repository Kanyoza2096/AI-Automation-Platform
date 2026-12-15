"""Workspace-scoped source resolution for the operational-attention surface.

Every read here is bounded and filtered by exactly one workspace. The resolver
never widens to another tenant, never writes, and never calls a provider
mutation path. Missing or failed sources are reported as source health rather
than replaced with invented records.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from services.operational_attention_contracts import (
    SourceHealth,
    SourceStatus,
    TenantScope,
    iso,
    utc_now,
)


SOURCE_GOVERNED_DECISIONS = "governed_decisions"
SOURCE_ACTION_OUTBOX = "action_outbox"
SOURCE_DIRECTOR_TASKS = "director_tasks"
SOURCE_DIRECTOR_ALERTS = "director_alerts"
SOURCE_META_INCIDENTS = "meta_incidents"
SOURCE_SECURITY_INCIDENTS = "security_incidents"
SOURCE_SECURITY_ALERTS = "security_alerts"
SOURCE_SECURITY_FINDINGS = "security_findings"
SOURCE_SITUATION_EVIDENCE = "situation_evidence"
SOURCE_DIRECTOR_RECOMMENDATIONS = "director_recommendations"

ALL_SOURCES = (
    SOURCE_GOVERNED_DECISIONS,
    SOURCE_ACTION_OUTBOX,
    SOURCE_DIRECTOR_TASKS,
    SOURCE_DIRECTOR_ALERTS,
    SOURCE_META_INCIDENTS,
    SOURCE_SECURITY_INCIDENTS,
    SOURCE_SECURITY_ALERTS,
    SOURCE_SECURITY_FINDINGS,
    SOURCE_SITUATION_EVIDENCE,
    SOURCE_DIRECTOR_RECOMMENDATIONS,
)


@dataclass
class ResolvedSources:
    """Raw authoritative snapshots plus per-source health."""

    workspace_id: str
    decisions: list[Mapping[str, Any]] = field(default_factory=list)
    action_outbox: list[Mapping[str, Any]] = field(default_factory=list)
    director_tasks: list[Mapping[str, Any]] = field(default_factory=list)
    director_alerts: list[Mapping[str, Any]] = field(default_factory=list)
    meta_incidents: list[Mapping[str, Any]] = field(default_factory=list)
    security_incidents: list[Mapping[str, Any]] = field(default_factory=list)
    security_alerts: list[Mapping[str, Any]] = field(default_factory=list)
    security_findings: list[Mapping[str, Any]] = field(default_factory=list)
    situation_sections: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    recommendations: list[Mapping[str, Any]] = field(default_factory=list)
    health: list[SourceHealth] = field(default_factory=list)
    resolved_at: str = field(default_factory=lambda: iso(utc_now()))

    def health_map(self) -> dict[str, SourceHealth]:
        return {item.source: item for item in self.health}


def _read_rows(
    db: Any,
    table: str,
    workspace_id: str,
    *,
    order: str = "created_at",
    limit: int = 200,
    extra_filters: Mapping[str, Any] | None = None,
) -> tuple[list[Mapping[str, Any]], str | None]:
    """Read bounded workspace rows. Return (rows, error_reason)."""
    if db is None:
        return [], "durable_store_unavailable"
    try:
        query = db.table(table).select("*").eq("workspace_id", workspace_id)
        for key, value in (extra_filters or {}).items():
            query = query.eq(key, value)
        try:
            query = query.order(order, desc=True)
        except Exception:
            pass
        result = query.limit(limit).execute()
        return [dict(row) for row in (getattr(result, "data", None) or [])], None
    except Exception as exc:  # noqa: BLE001 - report source unavailability
        return [], f"{table}:{type(exc).__name__}"


def _health(
    source: str,
    rows: list[Mapping[str, Any]],
    error: str | None,
    *,
    observed_at: str | None = None,
    tenant_scope: str = TenantScope.WORKSPACE.value,
) -> SourceHealth:
    status = SourceStatus.UNAVAILABLE.value if error else SourceStatus.LIVE.value
    return SourceHealth(
        source=source,
        status=status,
        record_count=len(rows),
        observed_at=observed_at or iso(utc_now()),
        tenant_scope=tenant_scope,
        error=error,
    )


def _as_mapping(value: Any) -> dict[str, Any] | None:
    """Normalize provider objects to a dict without importing provider models."""
    if isinstance(value, Mapping):
        return dict(value)
    if hasattr(value, "__dict__"):
        return dict(vars(value))
    return None


class SupabaseAttentionSourceResolver:
    """Resolve attention sources from the canonical service-role client."""

    def __init__(
        self,
        db: Any,
        *,
        runtime: Any = None,
        meta_engine: Any = None,
        director: Any = None,
        situation_provider: Callable[[str], Mapping[str, Any]] | None = None,
    ):
        self.db = db
        self.runtime = runtime
        self.meta_engine = meta_engine
        self.director = director
        self.situation_provider = situation_provider

    def _resolve_decisions(self, workspace_id: str, limit: int) -> tuple[list[Mapping[str, Any]], SourceHealth]:
        rows, error = _read_rows(self.db, "decisions", workspace_id, limit=limit)
        return rows, _health(SOURCE_GOVERNED_DECISIONS, rows, error)

    def _resolve_action_outbox(self, workspace_id: str, limit: int) -> tuple[list[Mapping[str, Any]], SourceHealth]:
        rows, error = _read_rows(self.db, "action_outbox", workspace_id, limit=limit)
        return rows, _health(SOURCE_ACTION_OUTBOX, rows, error)

    def _resolve_director_tasks(self, workspace_id: str, limit: int) -> tuple[list[Mapping[str, Any]], SourceHealth]:
        rows, error = _read_rows(
            self.db,
            "director_tasks",
            workspace_id,
            order="created_at",
            limit=limit,
            extra_filters={"scope_type": "workspace"},
        )
        if error:
            # Older deployments may not have scope_type. The retry still binds
            # workspace_id, so it cannot widen the tenant boundary.
            rows, error = _read_rows(self.db, "director_tasks", workspace_id, limit=limit)
        return rows, _health(SOURCE_DIRECTOR_TASKS, rows, error)

    def _resolve_director_alerts(self, workspace_id: str) -> tuple[list[Mapping[str, Any]], SourceHealth]:
        alerts: list[Mapping[str, Any]] = []
        providers = (self.director, self.meta_engine, self.runtime)
        for provider in providers:
            history = getattr(provider, "_alert_history", None) if provider is not None else None
            if not history:
                continue
            for item in list(history):
                mapped = _as_mapping(item)
                if mapped is None:
                    continue
                item_workspace = mapped.get("workspace_id")
                if item_workspace and str(item_workspace) not in {workspace_id, "platform"}:
                    continue
                alerts.append(mapped)
        configured = any(provider is not None for provider in providers)
        error = None if configured else "provider_not_configured"
        health = _health(SOURCE_DIRECTOR_ALERTS, alerts, error, tenant_scope=TenantScope.PLATFORM.value)
        return alerts, health

    def _resolve_meta_incidents(self, workspace_id: str) -> tuple[list[Mapping[str, Any]], SourceHealth]:
        incidents: list[Mapping[str, Any]] = []
        raw_values: list[Any] = []
        get_incidents = getattr(self.meta_engine, "get_incidents", None) if self.meta_engine is not None else None
        if callable(get_incidents):
            try:
                raw_values = list(get_incidents() or [])
            except Exception:
                raw_values = []
        if not raw_values:
            raw = getattr(self.meta_engine, "_incidents", None) if self.meta_engine is not None else None
            if isinstance(raw, Mapping):
                raw_values = list(raw.values())
            elif isinstance(raw, (list, tuple)):
                raw_values = list(raw)
        for value in raw_values:
            mapped = _as_mapping(value)
            if mapped is None:
                continue
            item_workspace = mapped.get("workspace_id")
            if item_workspace and str(item_workspace) not in {workspace_id, "platform"}:
                continue
            incidents.append(mapped)
        if incidents:
            return incidents, _health(
                SOURCE_META_INCIDENTS, incidents, None, tenant_scope=TenantScope.PLATFORM.value
            )

        # Fall back to the persisted platform snapshot. It is platform-scoped
        # operational health, never another tenant's records.
        if self.db is None:
            return [], _health(
                SOURCE_META_INCIDENTS, [], "durable_store_unavailable",
                tenant_scope=TenantScope.PLATFORM.value,
            )
        rows, error = _read_rows(self.db, "meta_engine_snapshots", "platform", order="timestamp", limit=1)
        if error is None and rows:
            snapshot = rows[0]
            payload = snapshot.get("payload")
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except ValueError:
                    payload = None
            if isinstance(payload, Mapping) and int(payload.get("active_incidents") or 0) > 0:
                incidents.append(
                    {
                        "id": f"meta-snapshot:{snapshot.get('timestamp') or snapshot.get('id') or 'latest'}",
                        "title": f"Meta Engine reports {int(payload.get('active_incidents'))} active incident(s)",
                        "severity": str(payload.get("overall_status") or "unknown"),
                        "status": "open",
                        "created_at": snapshot.get("timestamp"),
                        "aggregate": True,
                        "snapshot": payload,
                    }
                )
        return incidents, _health(
            SOURCE_META_INCIDENTS, incidents, error, tenant_scope=TenantScope.PLATFORM.value
        )

    def _resolve_security(
        self, workspace_id: str, limit: int
    ) -> tuple[
        list[Mapping[str, Any]],
        list[Mapping[str, Any]],
        list[Mapping[str, Any]],
        list[SourceHealth],
    ]:
        incidents, inc_error = _read_rows(self.db, "security_incidents", workspace_id, limit=limit)
        alerts, alert_error = _read_rows(self.db, "security_alerts", workspace_id, limit=limit)
        findings, finding_error = _read_rows(self.db, "security_findings", workspace_id, limit=limit)
        health = [
            _health(SOURCE_SECURITY_INCIDENTS, incidents, inc_error),
            _health(SOURCE_SECURITY_ALERTS, alerts, alert_error),
            _health(SOURCE_SECURITY_FINDINGS, findings, finding_error),
        ]
        return incidents, alerts, findings, health

    def _resolve_situation(self, workspace_id: str) -> tuple[Mapping[str, Mapping[str, Any]], SourceHealth]:
        sections: Mapping[str, Mapping[str, Any]] = {}
        error: str | None = None
        provider = self.situation_provider
        if provider is None and self.db is not None:
            def provider(ws: str) -> Mapping[str, Any]:  # type: ignore[no-redef]
                from services.vnext_platform_control_plane_read_model import (
                    build_platform_control_plane_read_model,
                )

                return build_platform_control_plane_read_model(ws, db=self.db, runtime=self.runtime)
        if provider is None:
            error = "provider_not_configured"
        else:
            try:
                payload = provider(workspace_id) or {}
                raw_sections = payload.get("sections") if isinstance(payload, Mapping) else None
                if isinstance(raw_sections, Mapping):
                    sections = {
                        str(name): dict(value)
                        for name, value in raw_sections.items()
                        if isinstance(value, Mapping)
                    }
            except Exception as exc:  # noqa: BLE001 - report source unavailability
                error = f"situation:{type(exc).__name__}"
        return sections, _health(SOURCE_SITUATION_EVIDENCE, list(sections.values()), error)

    def _resolve_recommendations(self, workspace_id: str, limit: int) -> tuple[list[Mapping[str, Any]], SourceHealth]:
        rows, error = _read_rows(
            self.db,
            "business_intelligence_recommendations",
            workspace_id,
            order="updated_at",
            limit=limit,
        )
        return rows, _health(SOURCE_DIRECTOR_RECOMMENDATIONS, rows, error)

    def resolve(self, workspace_id: str, *, limit: int = 200) -> ResolvedSources:
        scoped = str(workspace_id or "").strip()
        if not scoped:
            raise ValueError("workspace_id is required")
        bounded = max(1, min(int(limit), 500))
        resolved = ResolvedSources(workspace_id=scoped)

        resolved.decisions, health = self._resolve_decisions(scoped, bounded)
        resolved.health.append(health)
        resolved.action_outbox, health = self._resolve_action_outbox(scoped, bounded)
        resolved.health.append(health)
        resolved.director_tasks, health = self._resolve_director_tasks(scoped, bounded)
        resolved.health.append(health)
        resolved.director_alerts, health = self._resolve_director_alerts(scoped)
        resolved.health.append(health)
        resolved.meta_incidents, health = self._resolve_meta_incidents(scoped)
        resolved.health.append(health)
        incidents, alerts, findings, security_health = self._resolve_security(scoped, bounded)
        resolved.security_incidents = incidents
        resolved.security_alerts = alerts
        resolved.security_findings = findings
        resolved.health.extend(security_health)
        resolved.situation_sections, health = self._resolve_situation(scoped)
        resolved.health.append(health)
        resolved.recommendations, health = self._resolve_recommendations(scoped, bounded)
        resolved.health.append(health)
        return resolved


class StaticAttentionSourceResolver:
    """Deterministic resolver for tests and embedded read-only deployments."""

    def __init__(self, snapshot: ResolvedSources):
        self.snapshot = snapshot

    def resolve(self, workspace_id: str, *, limit: int = 200) -> ResolvedSources:
        if str(workspace_id) != str(self.snapshot.workspace_id):
            raise PermissionError("source snapshot belongs to a different workspace")
        return self.snapshot


__all__ = [
    "ResolvedSources",
    "SupabaseAttentionSourceResolver",
    "StaticAttentionSourceResolver",
    "ALL_SOURCES",
    "SOURCE_GOVERNED_DECISIONS",
    "SOURCE_ACTION_OUTBOX",
    "SOURCE_DIRECTOR_TASKS",
    "SOURCE_DIRECTOR_ALERTS",
    "SOURCE_META_INCIDENTS",
    "SOURCE_SECURITY_INCIDENTS",
    "SOURCE_SECURITY_ALERTS",
    "SOURCE_SECURITY_FINDINGS",
    "SOURCE_SITUATION_EVIDENCE",
    "SOURCE_DIRECTOR_RECOMMENDATIONS",
]
