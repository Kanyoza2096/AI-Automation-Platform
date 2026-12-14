"""Read-only capability registry projection tests.

Covers: discovery without central catalog edits, updates/removals, malformed
metadata, untrusted extension, permission-denied execution and stale/unverified
health. No test here grants permission, activates execution or trusts plugin
code.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from fastapi.testclient import TestClient

from services.director import Director, create_app
from services.director.capability_registry import (
    TRUST_MALFORMED,
    TRUST_TRUSTED,
    TRUST_UNTRUSTED,
    build_capability_registry,
    diff_registries,
)


FIXED_NOW = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def _clock() -> datetime:
    return FIXED_NOW


class _Manifest:
    def __init__(self, pack_id, version="1.0", display_name=None, dependencies=(),
                 execution_authority=False):
        self.pack_id = pack_id
        self.version = version
        self.display_name = display_name or pack_id
        self.dependencies = tuple(dependencies)
        self.execution_authority = execution_authority


def _obs(name, *, status="healthy", age_seconds=0):
    return SimpleNamespace(
        source=name,
        status=SimpleNamespace(value=status),
        timestamp=FIXED_NOW - timedelta(seconds=age_seconds),
    )


# ── Discovery without central catalog edits ────────────────────────────────

def test_new_sector_is_discovered_from_declared_metadata_without_catalog_edits():
    manifests = {"alpha": _Manifest("alpha")}
    first = build_capability_registry(sector_manifests=manifests, now=_clock)
    assert set(first["sectors"]) == {"alpha"}

    # Simulate a new sector appearing via its own declared metadata only.
    manifests["beta"] = _Manifest("beta", version="2.1")
    second = build_capability_registry(sector_manifests=manifests, now=_clock)
    assert set(second["sectors"]) == {"alpha", "beta"}

    diff = diff_registries(first, second)
    assert diff["changed"] is True
    assert diff["added"]["sectors"] == ["beta"]
    assert diff["removed"] == {}


def test_sector_update_and_removal_are_detected():
    manifests = {"alpha": _Manifest("alpha"), "beta": _Manifest("beta")}
    first = build_capability_registry(sector_manifests=manifests, now=_clock)

    manifests["alpha"] = _Manifest("alpha", version="9.9")  # update (version change)
    del manifests["beta"]  # removal
    second = build_capability_registry(sector_manifests=manifests, now=_clock)

    diff = diff_registries(first, second)
    assert diff["removed"]["sectors"] == ["beta"]
    assert second["sectors"]["alpha"]["version"] == "9.9"


def test_new_engine_in_topology_is_discovered_without_catalog_edits():
    topology = {"engine_a": ("event_bus",)}
    first = build_capability_registry(engine_topology=topology, now=_clock)
    assert set(first["engines"]) == {"engine_a"}
    assert first["engines"]["engine_a"]["truth"] == "UNAVAILABLE"

    topology["engine_b"] = ("engine_a",)
    second = build_capability_registry(engine_topology=topology, now=_clock)
    assert set(second["engines"]) == {"engine_a", "engine_b"}
    diff = diff_registries(first, second)
    assert diff["added"]["engines"] == ["engine_b"]


# ── Malformed metadata ─────────────────────────────────────────────────────

def test_malformed_sector_metadata_is_never_available():
    manifests = {
        "bad_version": _Manifest("bad_version", version="not-a-version"),
        "no_owner": _Manifest("no_owner"),
    }
    # Force owner missing by deleting the attribute path used by the projection.
    manifests["no_owner"].display_name = ""
    manifests["no_owner"].pack_id = "no_owner"

    registry = build_capability_registry(
        sector_manifests=manifests,
        observations={"bad_version": _obs("bad_version")},
        now=_clock,
    )
    entry = registry["sectors"]["bad_version"]
    assert entry["trust"] == TRUST_MALFORMED
    assert entry["truth"] == "UNAVAILABLE"
    assert "invalid_version" in entry["issues"]


# ── Untrusted extension ────────────────────────────────────────────────────

def test_extension_claiming_execution_authority_is_untrusted_and_unavailable():
    manifests = {"rogue": _Manifest("rogue", execution_authority=True)}
    registry = build_capability_registry(
        sector_manifests=manifests,
        observations={"rogue": _obs("rogue")},  # even with fresh evidence
        now=_clock,
    )
    entry = registry["sectors"]["rogue"]
    assert entry["trust"] == TRUST_UNTRUSTED
    assert entry["truth"] == "UNAVAILABLE"
    assert "declares_execution_authority" in entry["issues"]


# ── Stale / unverified health ──────────────────────────────────────────────

def test_fresh_evidence_is_available_stale_is_stale_and_missing_is_unavailable():
    manifests = {
        "fresh": _Manifest("fresh"),
        "stale": _Manifest("stale"),
        "never_observed": _Manifest("never_observed"),
    }
    registry = build_capability_registry(
        sector_manifests=manifests,
        observations={
            "fresh": _obs("fresh", age_seconds=10),
            "stale": _obs("stale", age_seconds=10_000),
        },
        now=_clock,
        max_age_seconds=300,
    )
    assert registry["sectors"]["fresh"]["truth"] == "AVAILABLE"
    assert registry["sectors"]["stale"]["truth"] == "STALE"
    assert registry["sectors"]["never_observed"]["truth"] == "UNAVAILABLE"


def test_static_capability_wiring_is_unknown_not_available():
    catalog = {
        "some_cap": {"runtime_dependencies_verified": False, "issues": []},
        "verified_cap": {"runtime_dependencies_verified": True, "issues": []},
    }
    registry = build_capability_registry(capability_catalog=catalog, now=_clock)
    assert registry["capabilities"]["some_cap"]["truth"] == "UNKNOWN"
    assert registry["capabilities"]["some_cap"]["reason"] == "static_wiring_only"
    # Only an explicit runtime-verified flag may ever reach AVAILABLE.
    assert registry["capabilities"]["verified_cap"]["truth"] == "AVAILABLE"


# ── Registry is read-only ──────────────────────────────────────────────────

def test_registry_declares_no_execution_authority():
    registry = build_capability_registry(now=_clock)
    assert registry["read_only"] is True
    assert registry["execution_authority_granted"] is False
    assert registry["can_execute"] is False


# ── Director projection + endpoint ─────────────────────────────────────────

def test_sector_added_after_boot_is_reconciled_via_discovery_hook():
    """A sector appearing in the live plugin registry is picked up on reconcile."""
    director = Director(supabase_client=None)

    class _LivePlugin:
        def __init__(self, pack_id):
            self._pack_id = pack_id

        def get_manifest(self):
            return _Manifest(self._pack_id)

    live_plugins = {"alpha": _LivePlugin("alpha")}
    # This is exactly the hook auto_discover_engines installs at boot.
    from services.director.core import _read_sector_manifests

    director._sector_manifest_provider = lambda: _read_sector_manifests(live_plugins)
    director._sector_manifests = _read_sector_manifests(live_plugins)

    first = director.capability_registry_snapshot()
    assert "alpha" in first["sectors"]

    live_plugins["beta"] = _LivePlugin("beta")  # new sector, no central edit
    director.reconcile_capability_registry()
    second = director.capability_registry_snapshot()
    assert set(second["sectors"]) >= {"alpha", "beta"}

    del live_plugins["beta"]  # removal
    diff = director.reconcile_capability_registry()
    assert diff["removed"].get("sectors") == ["beta"]


def test_director_registry_projects_existing_sources_and_is_unverified():
    director = Director(supabase_client=None)
    snapshot = director.capability_registry_snapshot()

    assert snapshot["schema"] == "kdo.capability-registry.v1"
    # Engine graph is a superset source; capabilities come from the catalog.
    assert len(snapshot["engines"]) >= len(director.observations)
    assert len(snapshot["capabilities"]) == len(director.capabilities)
    # No fabricated health: nothing is AVAILABLE without live evidence.
    assert snapshot["counts"]["by_truth"]["AVAILABLE"] == 0
    assert snapshot["can_execute"] is False


def test_catalog_endpoint_requires_authentication(monkeypatch):
    monkeypatch.delenv("MASTER_API_TOKEN", raising=False)
    monkeypatch.delenv("PYTHON_SERVICE_TOKEN", raising=False)
    director = Director(supabase_client=None)
    app = create_app(director)
    response = TestClient(app).get("/catalog")
    # 401/403 = denied; 503 = fail-closed when no internal auth is configured.
    assert response.status_code in (401, 403, 503)


def test_catalog_endpoint_returns_read_only_inventory(monkeypatch):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    director = Director(supabase_client=None)
    app = create_app(director)

    @app.middleware("http")
    async def canonical_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-test", role="owner", species_privileges=True,
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    response = TestClient(app).get(
        "/catalog", headers={"Authorization": "Bearer valid-user-session"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["read_only"] is True
    assert body["can_execute"] is False
    assert body["execution_authority_granted"] is False
    assert "engines" in body and "capabilities" in body and "sectors" in body
    assert "diff" in body
    # No execution endpoint is advertised by the registry.
    assert "execute" not in body


def test_blocked_capability_execution_is_denied_through_existing_route(monkeypatch):
    """The registry never routes execution; the existing governed path denies."""
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    director = Director(supabase_client=None)
    app = create_app(director)

    @app.middleware("http")
    async def canonical_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-test", role="owner", species_privileges=True,
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    client = TestClient(app)
    headers = {"Authorization": "Bearer valid-user-session"}
    # A BLOCKED capability must not execute; the registry surfaces it but never
    # adds an execution path of its own.
    response = client.post(
        "/capabilities/drop_database/execute", headers=headers, json={"params": {}}
    )
    body = response.json()
    # Denial is expressed as ok=false (HTTP 200 envelope), never a side effect.
    assert body.get("ok") is False
    assert body.get("status") == "governance_required"
    # The blocked capability is present in the inventory, marked blocked.
    catalog = director.capability_registry_snapshot()["capabilities"]
    assert catalog["drop_database"]["governance_mode"] == "blocked"
