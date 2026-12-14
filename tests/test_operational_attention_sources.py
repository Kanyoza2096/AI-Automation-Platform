"""Source-resolver tests: workspace scoping and safe source failure."""
import json
from types import SimpleNamespace

from services.operational_attention_sources import (
    SOURCE_ACTION_OUTBOX,
    SOURCE_DIRECTOR_ALERTS,
    SOURCE_META_INCIDENTS,
    SupabaseAttentionSourceResolver,
)


class FakeQuery:
    def __init__(self, db, table):
        self.db = db
        self.table = table
        self.filters = {}
        self._limit = None

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, key, value):
        self.filters[key] = value
        return self

    def order(self, *_args, **_kwargs):
        return self

    def limit(self, value):
        self._limit = value
        return self

    def execute(self):
        self.db.queries.append((self.table, dict(self.filters), self._limit))
        if self.table in self.db.fail_tables:
            raise RuntimeError(f"{self.table} unavailable")
        if self.table == "director_tasks" and "scope_type" in self.filters:
            if self.db.fail_scope_filter:
                raise RuntimeError("scope_type column missing")
        rows = self.db.rows.get(self.table, [])
        workspace = self.filters.get("workspace_id")
        if workspace is not None:
            rows = [row for row in rows if str(row.get("workspace_id")) == str(workspace)]
        return SimpleNamespace(data=rows[: self._limit] if self._limit else rows)


class FakeDB:
    def __init__(self, rows=None, *, fail_tables=None, fail_scope_filter=False):
        self.rows = rows or {}
        self.fail_tables = set(fail_tables or [])
        self.fail_scope_filter = fail_scope_filter
        self.queries = []

    def table(self, name):
        return FakeQuery(self, name)


def test_resolver_filters_every_tenant_table_by_the_requested_workspace():
    db = FakeDB(
        rows={
            "decisions": [{"decision_id": "d1", "workspace_id": "ws-1"}],
            "action_outbox": [{"intent_id": "i1", "workspace_id": "ws-1"}],
            "director_tasks": [{"id": "t1", "workspace_id": "ws-1"}],
            "security_incidents": [{"id": "s1", "workspace_id": "ws-1"}],
            "security_alerts": [],
            "security_findings": [],
            "business_intelligence_recommendations": [{"recommendation_id": "r1", "workspace_id": "ws-1"}],
        }
    )
    resolved = SupabaseAttentionSourceResolver(db).resolve("ws-1")
    tenant_tables = {
        "decisions",
        "action_outbox",
        "director_tasks",
        "security_incidents",
        "security_alerts",
        "security_findings",
        "business_intelligence_recommendations",
    }
    seen = {table for table, _filters, _limit in db.queries if table in tenant_tables}
    assert seen == tenant_tables
    for table, filters, _limit in db.queries:
        if table in tenant_tables:
            assert filters.get("workspace_id") == "ws-1"
    assert resolved.workspace_id == "ws-1"


def test_resolver_never_returns_another_tenants_rows():
    db = FakeDB(
        rows={
            "action_outbox": [
                {"intent_id": "i1", "workspace_id": "ws-1"},
                {"intent_id": "i2", "workspace_id": "ws-2"},
            ]
        }
    )
    resolved = SupabaseAttentionSourceResolver(db).resolve("ws-1")
    assert [row["intent_id"] for row in resolved.action_outbox] == ["i1"]


def test_resolver_reports_unavailable_source_and_keeps_others():
    db = FakeDB(
        rows={"decisions": [{"decision_id": "d1", "workspace_id": "ws-1"}]},
        fail_tables={"action_outbox"},
    )
    resolved = SupabaseAttentionSourceResolver(db).resolve("ws-1")
    health = resolved.health_map()
    assert health[SOURCE_ACTION_OUTBOX].status == "UNAVAILABLE"
    assert "action_outbox" in health[SOURCE_ACTION_OUTBOX].error
    assert resolved.decisions[0]["decision_id"] == "d1"


def test_director_tasks_falls_back_when_scope_column_is_missing():
    db = FakeDB(
        rows={"director_tasks": [{"id": "t1", "workspace_id": "ws-1"}]},
        fail_scope_filter=True,
    )
    resolved = SupabaseAttentionSourceResolver(db).resolve("ws-1")
    assert resolved.director_tasks[0]["id"] == "t1"
    assert resolved.health_map()["director_tasks"].status == "LIVE"


def test_provider_alerts_and_incidents_are_tenant_filtered():
    meta_engine = SimpleNamespace(
        _alert_history=[
            {"id": "a1", "workspace_id": "ws-1", "level": "high"},
            {"id": "a2", "workspace_id": "ws-2", "level": "critical"},
            {"id": "a3", "workspace_id": "platform", "level": "medium"},
        ],
        _incidents={
            "i1": {"id": "i1", "workspace_id": "ws-1"},
            "i2": {"id": "i2", "workspace_id": "ws-2"},
            "i3": {"id": "i3", "workspace_id": "platform"},
        },
    )
    resolved = SupabaseAttentionSourceResolver(FakeDB(), meta_engine=meta_engine).resolve("ws-1")
    assert {alert["id"] for alert in resolved.director_alerts} == {"a1", "a3"}
    assert {incident["id"] for incident in resolved.meta_incidents} == {"i1", "i3"}
    assert resolved.health_map()[SOURCE_DIRECTOR_ALERTS].tenant_scope == "platform"
    assert resolved.health_map()[SOURCE_META_INCIDENTS].tenant_scope == "platform"


def test_director_alert_history_is_used_when_attached():
    director = SimpleNamespace(_alert_history=[{"id": "a1", "level": "high", "message": "director alert"}])
    resolved = SupabaseAttentionSourceResolver(FakeDB(), director=director).resolve("ws-1")
    assert [alert["id"] for alert in resolved.director_alerts] == ["a1"]
    assert resolved.health_map()[SOURCE_DIRECTOR_ALERTS].status == "LIVE"


def test_meta_snapshot_fallback_projects_only_platform_aggregate():
    db = FakeDB(
        rows={
            "meta_engine_snapshots": [
                {
                    "id": "snap-1",
                    "workspace_id": "platform",
                    "timestamp": "2026-12-14T12:00:00+00:00",
                    "payload": json.dumps({"active_incidents": 2, "overall_status": "critical"}),
                }
            ]
        }
    )
    resolved = SupabaseAttentionSourceResolver(db).resolve("ws-1")
    assert len(resolved.meta_incidents) == 1
    incident = resolved.meta_incidents[0]
    assert incident["aggregate"] is True
    assert "2 active incident" in incident["title"]


def test_missing_durable_store_is_reported_not_fabricated():
    resolved = SupabaseAttentionSourceResolver(None).resolve("ws-1")
    assert resolved.decisions == []
    assert resolved.action_outbox == []
    assert all(health.status in {"UNAVAILABLE"} for health in resolved.health)
