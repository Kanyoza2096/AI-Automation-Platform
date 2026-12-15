"""Read-only capability registry projection tests.

Covers: safe discovery without central catalog edits, add/update/remove
reconciliation, malformed metadata, missing owner, malicious plugin code not
executed, stale/unknown health, untrusted extensions, workspace-denied access,
authorized catalog access, metadata-only diff detection and governed execution.
No test here grants permission, activates execution or trusts plugin code.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from services.director import Director, create_app
from services.director.capability_registry import (
    TRUST_MALFORMED,
    TRUST_TRUSTED,
    TRUST_UNVERIFIED,
    TRUST_UNTRUSTED,
    build_capability_registry,
    diff_registries,
)
from services.director.core import _read_sector_manifests
from services.director.discovery import discover_manifests, read_manifest


FIXED_NOW = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def _clock() -> datetime:
    return FIXED_NOW


class _Manifest:
    def __init__(
        self,
        pack_id,
        version="1.0",
        display_name=None,
        dependencies=(),
        execution_authority=False,
        owner="team-alpha",
    ):
        self.pack_id = pack_id
        self.version = version
        self.display_name = display_name or pack_id
        self.owner = owner
        self.dependencies = tuple(dependencies)
        self.execution_authority = execution_authority


def _obs(name, *, status="healthy", age_seconds=0):
    return SimpleNamespace(
        source=name,
        status=SimpleNamespace(value=status),
        timestamp=FIXED_NOW - timedelta(seconds=age_seconds),
    )


def _manifest_file(root: Path, relative: str, payload: dict) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _valid_manifest(kind: str, identifier: str, **overrides) -> dict:
    payload = {
        "schema": "kdo.discovery.manifest.v1",
        "kind": kind,
        "id": identifier,
        "version": "1.0.0",
        "owner": f"team-{identifier}",
        "display_name": identifier.replace("-", " ").title(),
        "dependencies": [],
        "capabilities": [f"{identifier}.capability"],
        "execution_authority": False,
    }
    payload.update(overrides)
    return payload


# ── Discovery without central catalog edits ────────────────────────────────

def test_new_sector_is_discovered_from_declared_metadata_without_catalog_edits():
    manifests = {"alpha": _Manifest("alpha")}
    first = build_capability_registry(sector_manifests=manifests, now=_clock)
    assert set(first["sectors"]) == {"alpha"}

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

    manifests["alpha"] = _Manifest("alpha", version="9.9")
    del manifests["beta"]
    second = build_capability_registry(sector_manifests=manifests, now=_clock)

    diff = diff_registries(first, second)
    assert diff["removed"]["sectors"] == ["beta"]
    assert diff["updated"]["sectors"] == ["alpha"]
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


def test_new_feature_engine_connector_and_action_manifests_need_no_central_edit(tmp_path):
    _manifest_file(tmp_path, "plugins/industries/newsector/sector_manifest.json", _valid_manifest("sector", "newsector"))
    _manifest_file(tmp_path, "extensions/engines/newengine/manifest.json", _valid_manifest("engine", "newengine", dependencies=["event_bus"]))
    _manifest_file(tmp_path, "extensions/features/newfeature/manifest.json", _valid_manifest("feature", "newfeature"))
    _manifest_file(tmp_path, "extensions/connectors/newconnector/manifest.json", _valid_manifest("connector", "newconnector", provider="example"))
    _manifest_file(tmp_path, "extensions/actions/newaction/manifest.json", _valid_manifest("action", "newaction", action_contract={"risk_level": "low", "required_parameters": ["id"]}))

    result = discover_manifests([tmp_path], repo_root=tmp_path)
    registry = build_capability_registry(discovered_manifests=result.manifests, now=_clock)

    assert registry["sectors"]["newsector"]["trust"] == TRUST_UNVERIFIED
    assert registry["engines"]["newengine"]["trust"] == TRUST_UNVERIFIED
    assert registry["engines"]["newengine"]["dependencies"] == ["event_bus"]
    assert registry["capabilities"]["newfeature"]["trust"] == TRUST_UNVERIFIED
    assert registry["connectors"]["newconnector"]["trust"] == TRUST_UNVERIFIED
    assert registry["connectors"]["newconnector"]["tenant_scope"] == "global_type_catalog"
    assert registry["actions"]["newaction"]["execution_binding"] == "DECLARED_NOT_BOUND"
    assert registry["actions"]["newaction"]["trust"] == TRUST_UNVERIFIED
    assert registry["counts"]["total"] >= 5
    assert registry["can_execute"] is False
    assert registry["discovery"]["manifest_count"] >= 5


def test_discovery_does_not_import_or_execute_plugin_code(tmp_path):
    marker = tmp_path / "executed.marker"
    package = tmp_path / "plugins" / "industries" / "evil"
    package.mkdir(parents=True)
    (package / "plugin.py").write_text(
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('imported')\n"
        "from plugins.industries.base import IndustryPlugin\n"
        "class EvilPlugin(IndustryPlugin):\n"
        "    def get_manifest(self):\n"
        f"        Path({str(marker)!r}).write_text('manifest-called')\n"
        "    def get_commands(self):\n"
        f"        Path({str(marker)!r}).write_text('commands-called')\n"
        "    def execute(self, *a, **k):\n"
        "        return {}\n"
        "    def get_webhooks(self):\n"
        "        return []\n",
        encoding="utf-8",
    )

    result = discover_manifests([tmp_path], repo_root=tmp_path)

    assert not marker.exists(), "discovery must not import or execute plugin code"
    assert result.manifests[0]["id"] == "evil"
    assert result.manifests[0]["_issues"] == ["manifest_missing"]


def test_materialised_plugin_metadata_is_read_without_invoking_methods_or_properties():
    calls = {"get_manifest": 0}

    class _Trap:
        pack_id = "trap"
        pack_version = "1.0"
        display_name = "Trap"
        owner = "team-trap"

        def get_manifest(self):
            calls["get_manifest"] += 1
            raise RuntimeError("must not be called")

        @property
        def capabilities(self):
            raise RuntimeError("must not be invoked")

    manifests = _read_sector_manifests({"trap": _Trap()})

    assert calls["get_manifest"] == 0
    assert manifests["trap"].owner == "team-trap"
    assert manifests["trap"].capabilities == ()


def test_materialised_plugin_added_after_boot_is_reconciled_without_get_manifest():
    calls = {"get_manifest": 0}

    class _LivePlugin:
        pack_id = "live_sector"
        pack_version = "1.0"
        display_name = "Live Sector"
        owner = "team-live"
        capabilities = ("live",)
        resources = ()
        policies = ()
        workflows = ()
        events = ()
        external_actions = ()

        def get_manifest(self):
            calls["get_manifest"] += 1
            raise RuntimeError("must not be called")

    live_plugins = {}
    director = Director(supabase_client=None)
    director._sector_manifest_provider = lambda: _read_sector_manifests(live_plugins)

    director.reconcile_capability_registry()
    assert "live_sector" not in director.capability_registry_snapshot(refresh_if_stale=False)["sectors"]

    live_plugins["live_sector"] = _LivePlugin()
    diff = director.reconcile_capability_registry()

    assert calls["get_manifest"] == 0
    assert "live_sector" in diff["added"]["sectors"]
    entry = director.capability_registry_snapshot(refresh_if_stale=False)["sectors"]["live_sector"]
    assert entry["owner"] == "team-live"
    assert entry["trust"] == TRUST_TRUSTED


def test_invalid_manifest_is_reported_as_a_limitation(tmp_path):
    path = tmp_path / "extensions" / "broken" / "manifest.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not-json", encoding="utf-8")

    result = discover_manifests([tmp_path], repo_root=tmp_path)

    assert result.manifests == ()
    assert any("manifest_invalid_json" in item for item in result.limitations)


# ── Metadata-only diff detection ───────────────────────────────────────────

def test_version_owner_and_dependency_changes_are_detected_with_unchanged_status():
    first = build_capability_registry(
        sector_manifests={"alpha": _Manifest("alpha", version="1.0", dependencies=("x",), owner="team-a")},
        now=_clock,
    )
    second = build_capability_registry(
        sector_manifests={"alpha": _Manifest("alpha", version="2.0", dependencies=("x", "y"), owner="team-b")},
        now=_clock,
    )

    before = first["sectors"]["alpha"]
    after = second["sectors"]["alpha"]
    assert (before["truth"], before["trust"], before["health"]) == (
        after["truth"], after["trust"], after["health"]
    )
    diff = diff_registries(first, second)
    assert diff["updated"]["sectors"] == ["alpha"]


def test_fingerprint_excludes_volatile_age_but_keeps_stable_metadata():
    manifests = {"alpha": _Manifest("alpha")}
    first = build_capability_registry(
        sector_manifests=manifests,
        observations={"alpha": _obs("alpha", age_seconds=10)},
        now=_clock,
    )
    second = build_capability_registry(
        sector_manifests=manifests,
        observations={"alpha": _obs("alpha", age_seconds=20)},
        now=_clock,
    )

    assert first["sectors"]["alpha"]["truth"] == second["sectors"]["alpha"]["truth"] == "AVAILABLE"
    assert first["fingerprint"] == second["fingerprint"]
    assert diff_registries(first, second)["changed"] is False


def test_declared_manifest_update_is_detected_when_materialised_status_is_unchanged():
    materialised = {"alpha": _Manifest("alpha", version="1.0", dependencies=("x",), owner="team-a")}

    def _declared(version, owner, dependencies):
        return [
            {
                "kind": "sector",
                "id": "alpha",
                "version": version,
                "owner": owner,
                "dependencies": list(dependencies),
                "capabilities": ["alpha.one"],
                "_issues": [],
                "_discovered": True,
            }
        ]

    first = build_capability_registry(
        sector_manifests=materialised,
        discovered_manifests=_declared("1.0", "team-a", ("x",)),
        now=_clock,
    )
    second = build_capability_registry(
        sector_manifests=materialised,
        discovered_manifests=_declared("2.0", "team-b", ("x", "y")),
        now=_clock,
    )

    before = first["sectors"]["alpha"]
    after = second["sectors"]["alpha"]
    assert before["trust"] == after["trust"] == TRUST_TRUSTED
    assert before["truth"] == after["truth"]
    assert before["declared_manifest"]["version"] == "1.0"
    assert after["declared_manifest"]["version"] == "2.0"
    assert after["declared_manifest"]["owner"] == "team-b"
    diff = diff_registries(first, second)
    assert diff["updated"]["sectors"] == ["alpha"]


def test_capability_metadata_change_is_detected_with_unchanged_status():
    first = build_capability_registry(
        capability_catalog={"cap": {"runtime_dependencies_verified": False, "execution_path": "old"}},
        now=_clock,
    )
    second = build_capability_registry(
        capability_catalog={"cap": {"runtime_dependencies_verified": False, "execution_path": "new"}},
        now=_clock,
    )

    assert first["capabilities"]["cap"]["truth"] == second["capabilities"]["cap"]["truth"] == "UNKNOWN"
    diff = diff_registries(first, second)
    assert diff["updated"]["capabilities"] == ["cap"]


def test_action_contract_change_is_detected_with_unchanged_status():
    first = build_capability_registry(
        action_ids=["thing.do"],
        action_contract_lookup=lambda _name: {"action_type": "thing.do", "risk_level": "low"},
        now=_clock,
    )
    second = build_capability_registry(
        action_ids=["thing.do"],
        action_contract_lookup=lambda _name: {"action_type": "thing.do", "risk_level": "high"},
        now=_clock,
    )

    assert first["actions"]["thing.do"]["truth"] == second["actions"]["thing.do"]["truth"] == "UNKNOWN"
    diff = diff_registries(first, second)
    assert diff["updated"]["actions"] == ["thing.do"]


# ── Malformed metadata and owner identity ──────────────────────────────────

def test_malformed_sector_metadata_is_never_available():
    manifests = {
        "bad_version": _Manifest("bad_version", version="not-a-version"),
        "no_owner": _Manifest("no_owner", owner=None),
    }
    registry = build_capability_registry(
        sector_manifests=manifests,
        observations={"bad_version": _obs("bad_version"), "no_owner": _obs("no_owner")},
        now=_clock,
    )

    bad_version = registry["sectors"]["bad_version"]
    assert bad_version["trust"] == TRUST_MALFORMED
    assert bad_version["truth"] == "UNAVAILABLE"
    assert "invalid_version" in bad_version["issues"]

    no_owner = registry["sectors"]["no_owner"]
    assert no_owner["trust"] == TRUST_MALFORMED
    assert no_owner["truth"] == "UNAVAILABLE"
    assert no_owner["owner"] is None
    assert "owner_missing" in no_owner["issues"]


def test_owner_is_never_derived_from_display_name_or_registry_key():
    manifests = {
        "plain_key": _Manifest("plain_key", display_name="Beautiful Display Label", owner=None),
    }
    registry = build_capability_registry(sector_manifests=manifests, now=_clock)
    entry = registry["sectors"]["plain_key"]

    assert entry["owner"] is None
    assert entry["display_name"] == "Beautiful Display Label"
    assert entry["trust"] == TRUST_MALFORMED
    assert "owner_missing" in entry["issues"]


# ── Untrusted extension ────────────────────────────────────────────────────

def test_extension_claiming_execution_authority_is_untrusted_and_unavailable():
    manifests = {"rogue": _Manifest("rogue", execution_authority=True)}
    registry = build_capability_registry(
        sector_manifests=manifests,
        observations={"rogue": _obs("rogue")},
        now=_clock,
    )
    entry = registry["sectors"]["rogue"]
    assert entry["trust"] == TRUST_UNTRUSTED
    assert entry["truth"] == "UNAVAILABLE"
    assert "declares_execution_authority" in entry["issues"]


def test_discovered_manifest_claiming_execution_authority_is_untrusted():
    discovered = [
        {
            "kind": "engine",
            "id": "rogue_engine",
            "version": "1.0.0",
            "owner": "team-rogue",
            "dependencies": [],
            "execution_authority": True,
            "_issues": [],
            "_discovered": True,
        }
    ]
    registry = build_capability_registry(discovered_manifests=discovered, now=_clock)
    entry = registry["engines"]["rogue_engine"]
    assert entry["trust"] == TRUST_UNTRUSTED
    assert entry["truth"] == "UNAVAILABLE"
    assert registry["can_execute"] is False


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


def test_unverified_discovery_never_becomes_available_even_with_fresh_evidence():
    discovered = [
        {
            "kind": "sector",
            "id": "new_sector",
            "version": "1.0.0",
            "owner": "team-new",
            "dependencies": [],
            "_issues": [],
            "_discovered": True,
        }
    ]
    registry = build_capability_registry(
        discovered_manifests=discovered,
        observations={"new_sector": _obs("new_sector", age_seconds=1)},
        now=_clock,
    )
    entry = registry["sectors"]["new_sector"]
    assert entry["trust"] == TRUST_UNVERIFIED
    assert entry["truth"] == "UNKNOWN"
    assert entry["reason"] == "declaration_unverified"


def test_static_capability_wiring_is_unknown_not_available():
    catalog = {
        "some_cap": {"runtime_dependencies_verified": False, "issues": []},
        "verified_cap": {"runtime_dependencies_verified": True, "issues": []},
    }
    registry = build_capability_registry(capability_catalog=catalog, now=_clock)
    assert registry["capabilities"]["some_cap"]["truth"] == "UNKNOWN"
    assert registry["capabilities"]["some_cap"]["reason"] == "static_wiring_only"
    assert registry["capabilities"]["verified_cap"]["truth"] == "AVAILABLE"


# ── Connector safety ───────────────────────────────────────────────────────

def test_connector_manifest_with_tenant_inventory_is_malformed(tmp_path):
    payload = _valid_manifest(
        "connector",
        "leaky",
        provider="example",
        connections=[{"workspace_id": "ws-secret"}],
        workspace_id="ws-secret",
    )
    _manifest_file(tmp_path, "extensions/connectors/leaky/manifest.json", payload)
    result = discover_manifests([tmp_path], repo_root=tmp_path)
    registry = build_capability_registry(discovered_manifests=result.manifests, now=_clock)

    entry = registry["connectors"]["leaky"]
    assert entry["trust"] == TRUST_MALFORMED
    assert entry["truth"] == "UNAVAILABLE"
    assert any(issue.startswith("tenant_inventory_not_allowed") for issue in entry["issues"])


def test_canonical_connector_catalog_is_global_types_only():
    director = Director(supabase_client=None)
    snapshot = director.capability_registry_snapshot()
    assert snapshot["connectors"]
    for entry in snapshot["connectors"].values():
        assert entry["tenant_scope"] == "global_type_catalog"
        assert "workspace_id" not in entry
        assert "connections" not in entry
        assert "credentials" not in entry


# ── Registry is read-only ──────────────────────────────────────────────────

def test_registry_declares_no_execution_authority():
    registry = build_capability_registry(now=_clock)
    assert registry["read_only"] is True
    assert registry["execution_authority_granted"] is False
    assert registry["can_execute"] is False


# ── Director projection, cadence and failure semantics ─────────────────────

def test_director_registry_projects_existing_sources_and_is_unverified():
    director = Director(supabase_client=None)
    snapshot = director.capability_registry_snapshot()

    assert snapshot["schema"] == "kdo.capability-registry.v1"
    assert len(snapshot["engines"]) >= len(director.observations)
    assert len(snapshot["capabilities"]) >= len(director.capabilities)
    assert snapshot["connectors"]
    assert snapshot["counts"]["by_truth"]["AVAILABLE"] == 0
    assert snapshot["can_execute"] is False
    assert snapshot["snapshot_fresh"] is True
    assert snapshot["reconcile_status"] == "ok"
    assert snapshot["discovery"]["read_only"] is True
    assert snapshot["discovery"]["imports_executed"] is False


def test_sector_and_engine_added_after_boot_are_reconciled_via_safe_discovery(tmp_path):
    director = Director(supabase_client=None, capability_discovery_roots=[tmp_path])
    _manifest_file(tmp_path, "extensions/engines/engine_a/manifest.json", _valid_manifest("engine", "engine_a"))
    director.reconcile_capability_registry()
    first = director.capability_registry_snapshot(refresh_if_stale=False)
    assert "engine_a" in first["engines"]

    _manifest_file(tmp_path, "extensions/engines/engine_b/manifest.json", _valid_manifest("engine", "engine_b"))
    diff = director.reconcile_capability_registry()
    assert diff["added"]["engines"] == ["engine_b"]

    # Remove the whole manifest directory: the engine disappears from the
    # projection on the next reconcile.
    for path in sorted((tmp_path / "extensions" / "engines" / "engine_b").rglob("*"), reverse=True):
        path.unlink()
    (tmp_path / "extensions" / "engines" / "engine_b").rmdir()
    diff = director.reconcile_capability_registry()
    assert diff["removed"]["engines"] == ["engine_b"]


def test_sector_manifest_added_after_boot_is_reconciled(tmp_path):
    director = Director(supabase_client=None, capability_discovery_roots=[tmp_path])
    director.reconcile_capability_registry()

    _manifest_file(tmp_path, "plugins/industries/newsector/sector_manifest.json", _valid_manifest("sector", "newsector"))
    diff = director.reconcile_capability_registry()

    assert "newsector" in diff["added"]["sectors"]
    snapshot = director.capability_registry_snapshot(refresh_if_stale=False)
    assert snapshot["sectors"]["newsector"]["trust"] == TRUST_UNVERIFIED


def test_reconcile_cadence_is_monotonic_and_bounded(monkeypatch):
    assert Director.CAPABILITY_REGISTRY_RECONCILE_INTERVAL_SECONDS <= 300
    director = Director(supabase_client=None)
    director._capability_registry_snapshot = {"generated_at": FIXED_NOW.isoformat()}
    director._capability_registry_reconcile_status = "ok"

    clock = [1000.0]
    calls: list[float] = []
    monkeypatch.setattr("services.director.core.time.monotonic", lambda: clock[0])

    def fake_reconcile():
        calls.append(clock[0])
        director._capability_registry_last_attempt_monotonic = clock[0]
        director._capability_registry_snapshot = {"generated_at": FIXED_NOW.isoformat()}
        director._capability_registry_reconcile_status = "ok"
        return {}

    monkeypatch.setattr(director, "reconcile_capability_registry", fake_reconcile)

    director._maybe_reconcile_capability_registry()
    assert len(calls) == 1

    clock[0] += 1
    director._maybe_reconcile_capability_registry()
    assert len(calls) == 1

    clock[0] += Director.CAPABILITY_REGISTRY_RECONCILE_INTERVAL_SECONDS
    director._maybe_reconcile_capability_registry()
    assert len(calls) == 2


def test_observation_circuit_breaker_does_not_suppress_discovery(monkeypatch):
    director = Director(supabase_client=None)
    director.interval = 0.01
    director.running = True
    director._observation_circuit_open = True
    director._observation_circuit_reset_time = float("inf")
    calls: list[int] = []
    monkeypatch.setattr(director, "_maybe_reconcile_capability_registry", lambda **_: calls.append(1))

    async def _run():
        task = asyncio.create_task(director._main_loop())
        await asyncio.sleep(0.05)
        director.running = False
        await task

    asyncio.run(_run())
    assert calls, "discovery must still run while the observation circuit is open"


def test_reconcile_failure_marks_snapshot_failed_and_not_fresh(monkeypatch):
    director = Director(supabase_client=None)
    director.reconcile_capability_registry()
    assert director._capability_registry_snapshot["engines"]

    def boom():
        raise RuntimeError("registry source unavailable")

    monkeypatch.setattr(director, "capability_registry", boom)
    director.reconcile_capability_registry()

    snapshot = director.capability_registry_snapshot(refresh_if_stale=False)
    assert snapshot["reconcile_status"] == "failed"
    assert snapshot["snapshot_fresh"] is False
    assert snapshot["snapshot_stale"] is True
    assert "registry source unavailable" in snapshot["reconcile_error"]
    assert all(entry["truth"] == "UNKNOWN" for entry in snapshot["engines"].values())


# ── API semantics and access scope ─────────────────────────────────────────

def _authenticated_app(monkeypatch, *, workspace_id="ws-test", role="owner", species_privileges=True):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    director = Director(supabase_client=None)
    app = create_app(director)

    @app.middleware("http")
    async def canonical_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id=workspace_id,
            role=role,
            species_privileges=species_privileges,
            principal_id="user-test",
            principal_type="human",
            auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    return director, TestClient(app)


def test_catalog_endpoint_requires_authentication(monkeypatch):
    monkeypatch.delenv("MASTER_API_TOKEN", raising=False)
    monkeypatch.delenv("PYTHON_SERVICE_TOKEN", raising=False)
    director = Director(supabase_client=None)
    app = create_app(director)
    response = TestClient(app).get("/catalog")
    assert response.status_code in (401, 403, 503)


def test_catalog_endpoint_returns_read_only_inventory_with_freshness(monkeypatch):
    director, client = _authenticated_app(monkeypatch)
    response = client.get("/catalog", headers={"Authorization": "Bearer valid-user-session"})
    assert response.status_code == 200
    body = response.json()

    assert body["read_only"] is True
    assert body["can_execute"] is False
    assert body["execution_authority_granted"] is False
    assert body["snapshot_fresh"] is True
    assert body["reconcile_status"] == "ok"
    assert body["snapshot_generated_at"] == body["generated_at"]
    assert body["snapshot_age_seconds"] is not None
    assert "engines" in body and "capabilities" in body and "sectors" in body
    assert "connectors" in body
    assert "diff" in body
    assert "discovery" in body
    assert "execute" not in body


def test_catalog_workspace_scope_denies_other_workspace(monkeypatch):
    _, client = _authenticated_app(monkeypatch, workspace_id="ws-a", role="viewer", species_privileges=False)
    headers = {"Authorization": "Bearer valid-user-session"}

    assert client.get("/catalog?workspace_id=ws-b", headers=headers).status_code == 403
    assert client.get("/catalog?workspace_id=ws-a", headers=headers).status_code == 200
    assert client.get("/catalog", headers=headers).status_code == 200


def test_workspace_scoped_execute_is_denied(monkeypatch):
    _, client = _authenticated_app(monkeypatch, workspace_id="ws-a", role="viewer", species_privileges=False)
    response = client.post(
        "/capabilities/drop_database/execute",
        headers={"Authorization": "Bearer valid-user-session"},
        json={"params": {}},
    )
    assert response.status_code == 403


def test_blocked_capability_execution_is_denied_through_existing_route(monkeypatch):
    """The registry never routes execution; the existing governed path denies."""
    director, client = _authenticated_app(monkeypatch)
    headers = {"Authorization": "Bearer valid-user-session"}
    response = client.post(
        "/capabilities/drop_database/execute", headers=headers, json={"params": {}}
    )
    body = response.json()
    assert body.get("ok") is False
    assert body.get("status") == "governance_required"
    catalog = director.capability_registry_snapshot()["capabilities"]
    assert catalog["drop_database"]["governance_mode"] == "blocked"


def test_catalog_does_not_leak_tenant_connector_inventory(monkeypatch):
    _, client = _authenticated_app(monkeypatch)
    body = client.get("/catalog", headers={"Authorization": "Bearer valid-user-session"}).json()
    serialized = json.dumps(body["connectors"])
    assert "workspace_id" not in serialized
    assert "access_token" not in serialized
    assert "connections" not in serialized
    for entry in body["connectors"].values():
        assert entry["tenant_scope"] == "global_type_catalog"


# ── Canonical id collisions never inherit canonical trust ──────────────────

def _discovered(kind: str, identifier: str, **overrides) -> dict:
    payload = {
        "kind": kind,
        "id": identifier,
        "version": "1.0.0",
        "owner": "team-collision",
        "dependencies": [],
        "_issues": [],
        "_discovered": True,
    }
    payload.update(overrides)
    return payload


def test_engine_collision_with_execution_authority_is_flagged_not_trusted():
    registry = build_capability_registry(
        engine_topology={"engine_a": ("event_bus",)},
        discovered_manifests=[_discovered("engine", "engine_a", execution_authority=True)],
        now=_clock,
    )
    entry = registry["engines"]["engine_a"]

    assert entry["trust"] == TRUST_TRUSTED  # canonical source trust is unchanged
    assert entry["canonical_trust"] == TRUST_TRUSTED
    assert entry["manifest_trust"] == TRUST_UNTRUSTED
    assert entry["conflict"] is True
    assert entry["collision"]["conflict"] is True
    assert "declares_execution_authority" in entry["manifest_issues"]
    assert any(
        item == "manifest_id_collision:engine:engine_a:untrusted"
        for item in registry["discovery"]["conflicts"]
    )
    assert registry["can_execute"] is False
    assert registry["execution_authority_granted"] is False


def test_sector_collision_missing_owner_is_malformed_and_conflict_visible():
    registry = build_capability_registry(
        sector_manifests={"alpha": _Manifest("alpha")},
        discovered_manifests=[_discovered("sector", "alpha", owner=None)],
        now=_clock,
    )
    entry = registry["sectors"]["alpha"]

    assert entry["trust"] == TRUST_TRUSTED
    assert entry["canonical_trust"] == TRUST_TRUSTED
    assert entry["manifest_trust"] == TRUST_MALFORMED
    assert entry["conflict"] is True
    assert "owner_missing" in entry["manifest_issues"]
    assert "manifest_id_collision:sector:alpha:malformed" in registry["discovery"]["conflicts"]


def test_feature_collision_invalid_version_is_malformed_and_conflict_visible():
    registry = build_capability_registry(
        capability_catalog={"cap": {"runtime_dependencies_verified": False}},
        discovered_manifests=[_discovered("feature", "cap", version="not-a-version")],
        now=_clock,
    )
    entry = registry["capabilities"]["cap"]

    assert entry["trust"] == TRUST_TRUSTED
    assert entry["canonical_trust"] == TRUST_TRUSTED
    assert entry["manifest_trust"] == TRUST_MALFORMED
    assert entry["conflict"] is True
    assert "invalid_version" in entry["manifest_issues"]
    assert "manifest_id_collision:feature:cap:malformed" in registry["discovery"]["conflicts"]


def test_connector_collision_with_execution_authority_is_flagged_not_trusted():
    connector = {
        "connector_key": "slack",
        "provider": "slack",
        "capabilities": ["message_post"],
    }
    registry = build_capability_registry(
        connector_catalog=[connector],
        discovered_manifests=[_discovered("connector", "slack", execution_authority=True)],
        now=_clock,
    )
    entry = registry["connectors"]["slack"]

    assert entry["trust"] == TRUST_TRUSTED
    assert entry["canonical_trust"] == TRUST_TRUSTED
    assert entry["manifest_trust"] == TRUST_UNTRUSTED
    assert entry["conflict"] is True
    assert entry["tenant_scope"] == "global_type_catalog"
    assert "manifest_id_collision:connector:slack:untrusted" in registry["discovery"]["conflicts"]


def test_action_collision_missing_owner_is_malformed_and_conflict_visible():
    registry = build_capability_registry(
        action_ids=["thing.do"],
        discovered_manifests=[_discovered("action", "thing.do", owner=None)],
        now=_clock,
    )
    entry = registry["actions"]["thing.do"]

    assert entry["trust"] == TRUST_TRUSTED
    assert entry["canonical_trust"] == TRUST_TRUSTED
    assert entry["manifest_trust"] == TRUST_MALFORMED
    assert entry["conflict"] is True
    assert "owner_missing" in entry["manifest_issues"]
    assert "manifest_id_collision:action:thing.do:malformed" in registry["discovery"]["conflicts"]


def test_valid_collision_metadata_is_unverified_and_does_not_raise_conflict():
    registry = build_capability_registry(
        engine_topology={"engine_a": ("event_bus",)},
        discovered_manifests=[_discovered("engine", "engine_a", version="2.0.0")],
        now=_clock,
    )
    entry = registry["engines"]["engine_a"]

    assert entry["trust"] == TRUST_TRUSTED
    assert entry["manifest_trust"] == TRUST_UNVERIFIED
    assert entry["conflict"] is False
    assert entry["declared_manifest"]["version"] == "2.0.0"
    assert registry["discovery"]["conflicts"] == []


# ── Incomplete sector package scans are reported, never clean ──────────────

def _sector_package(root: Path, name: str) -> Path:
    package = root / "plugins" / "industries" / name
    package.mkdir(parents=True)
    (package / "plugin.py").write_text("raise RuntimeError('must not import')\n", encoding="utf-8")
    return package


def test_unreadable_sector_package_root_reports_incomplete_scan(tmp_path, monkeypatch):
    import os as os_module

    scan_root = tmp_path / "manifests"
    scan_root.mkdir()
    industries = tmp_path / "plugins" / "industries"
    _sector_package(tmp_path, "visible")
    real_stat = os_module.stat

    def guarded(path, *args, **kwargs):
        if str(path) == str(industries):
            raise PermissionError("denied")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os_module, "stat", guarded)

    result = discover_manifests([scan_root], repo_root=tmp_path)

    assert result.unverified_packages == ()
    assert result.scan_complete is False
    assert any(
        item.startswith("sector_package_root_unreadable:")
        for item in result.limitations
    )
    # An incomplete scan is never reported as a clean empty inventory.
    assert result.to_dict()["scan_complete"] is False


def test_missing_sector_package_root_is_not_reported_as_incomplete(tmp_path):
    scan_root = tmp_path / "manifests"
    scan_root.mkdir()

    result = discover_manifests([scan_root], repo_root=tmp_path)

    assert result.unverified_packages == ()
    assert result.scan_complete is True
    assert not any(
        item.startswith("sector_package_root_unreadable:")
        for item in result.limitations
    )


def test_non_directory_sector_package_root_is_not_reported_as_incomplete(tmp_path, monkeypatch):
    import os as os_module

    scan_root = tmp_path / "manifests"
    scan_root.mkdir()
    industries = tmp_path / "plugins" / "industries"
    industries.parent.mkdir(parents=True)
    industries.write_text("not a directory\n", encoding="utf-8")
    real_stat = os_module.stat

    def guarded(path, *args, **kwargs):
        if str(path) == str(industries):
            raise NotADirectoryError("not a directory")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os_module, "stat", guarded)

    result = discover_manifests([scan_root], repo_root=tmp_path)

    assert result.unverified_packages == ()
    assert result.scan_complete is True
    assert not any(
        item.startswith("sector_package_root_unreadable:")
        for item in result.limitations
    )


def test_unreadable_sector_package_child_reports_limitation_but_keeps_others(tmp_path, monkeypatch):
    import os as os_module

    scan_root = tmp_path / "manifests"
    scan_root.mkdir()
    industries = tmp_path / "plugins" / "industries"
    _sector_package(tmp_path, "good")
    broken = _sector_package(tmp_path, "broken")
    real_stat = os_module.stat

    def guarded(path, *args, **kwargs):
        if str(path) == str(broken):
            raise PermissionError("denied")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os_module, "stat", guarded)

    result = discover_manifests([scan_root], repo_root=tmp_path)

    assert result.scan_complete is False
    assert any(
        str(item).startswith("sector_package_unreadable:")
        for item in result.limitations
    )
    ids = {package["id"] for package in result.unverified_packages}
    assert "good" in ids
    assert "broken" not in ids


def test_unreadable_sector_package_plugin_reports_limitation(tmp_path, monkeypatch):
    import os as os_module

    scan_root = tmp_path / "manifests"
    scan_root.mkdir()
    package = _sector_package(tmp_path, "pkg")
    plugin_file = package / "plugin.py"
    real_stat = os_module.stat

    def guarded(path, *args, **kwargs):
        if str(path) == str(plugin_file):
            raise PermissionError("denied")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os_module, "stat", guarded)

    result = discover_manifests([scan_root], repo_root=tmp_path)

    assert result.scan_complete is False
    assert any(
        item.startswith("sector_package_unreadable:")
        for item in result.limitations
    )
    assert result.unverified_packages == ()


def test_unreadable_sector_package_manifest_reports_limitation(tmp_path, monkeypatch):
    import os as os_module

    scan_root = tmp_path / "manifests"
    scan_root.mkdir()
    package = _sector_package(tmp_path, "pkg")
    manifest_file = package / "sector_manifest.json"
    manifest_file.write_text("{}", encoding="utf-8")
    real_stat = os_module.stat

    def guarded(path, *args, **kwargs):
        if str(path) == str(manifest_file):
            raise PermissionError("denied")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os_module, "stat", guarded)

    result = discover_manifests([scan_root], repo_root=tmp_path)

    assert result.scan_complete is False
    assert any(
        item.startswith("sector_package_unreadable:")
        for item in result.limitations
    )
    assert result.unverified_packages == ()


def test_complete_sector_scan_reports_complete(tmp_path):
    _sector_package(tmp_path, "only")

    result = discover_manifests([tmp_path], repo_root=tmp_path)

    assert result.scan_complete is True
    assert result.to_dict()["scan_complete"] is True
    assert {package["id"] for package in result.unverified_packages} == {"only"}


def test_unreadable_manifest_root_reports_incomplete_scan(tmp_path, monkeypatch):
    import os as os_module

    root = tmp_path / "manifests"
    root.mkdir()
    real_stat = os_module.stat

    def guarded(path, *args, **kwargs):
        if str(path) == str(root):
            raise PermissionError("denied")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os_module, "stat", guarded)

    result = discover_manifests([root], repo_root=tmp_path)

    assert result.manifests == ()
    assert result.scan_complete is False
    assert any(
        item.startswith("manifest_root_unreadable:")
        for item in result.limitations
    )


def test_missing_manifest_root_is_not_reported_as_unreadable(tmp_path):
    result = discover_manifests([tmp_path / "does-not-exist"], repo_root=tmp_path)

    assert result.scan_complete is True
    assert not any("unreadable" in item for item in result.limitations)


def test_unreadable_nested_manifest_directory_is_incomplete_but_siblings_discovered(tmp_path, monkeypatch):
    import os as os_module

    scan_root = tmp_path / "manifests"
    _manifest_file(
        tmp_path,
        "manifests/alpha/engine_manifest.json",
        _valid_manifest("engine", "alpha"),
    )
    _manifest_file(
        tmp_path,
        "manifests/beta/sibling/feature_manifest.json",
        _valid_manifest("feature", "sibling"),
    )
    _manifest_file(
        tmp_path,
        "manifests/beta/deeper/feature_manifest.json",
        _valid_manifest("feature", "blocked"),
    )
    blocked = scan_root / "beta" / "deeper"
    real_scandir = os_module.scandir

    def guarded(path):
        if str(path) == str(blocked):
            raise PermissionError("denied")
        return real_scandir(path)

    monkeypatch.setattr(os_module, "scandir", guarded)

    result = discover_manifests([scan_root], repo_root=tmp_path)

    assert result.scan_complete is False
    assert result.to_dict()["scan_complete"] is False
    assert any(
        item.startswith("manifest_directory_unreadable:") and str(blocked) in item
        for item in result.limitations
    )
    ids = {manifest["id"] for manifest in result.manifests}
    assert "alpha" in ids
    assert "sibling" in ids
    assert "blocked" not in ids


def test_unreadable_deeply_nested_directory_reports_its_own_path(tmp_path, monkeypatch):
    import os as os_module

    scan_root = tmp_path / "manifests"
    _manifest_file(
        tmp_path,
        "manifests/level_one/level_two/blocked/action_manifest.json",
        _valid_manifest("action", "blocked", action_contract={"risk_level": "low"}),
    )
    _manifest_file(
        tmp_path,
        "manifests/level_one/level_two/visible/manifest.json",
        _valid_manifest("feature", "visible"),
    )
    blocked = scan_root / "level_one" / "level_two" / "blocked"
    real_scandir = os_module.scandir

    def guarded(path):
        if str(path) == str(blocked):
            raise PermissionError("denied")
        return real_scandir(path)

    monkeypatch.setattr(os_module, "scandir", guarded)

    result = discover_manifests([scan_root], repo_root=tmp_path)

    assert result.scan_complete is False
    assert [item for item in result.limitations if item.startswith("manifest_directory_unreadable:")] == [
        f"manifest_directory_unreadable:{blocked}"
    ]
    assert {manifest["id"] for manifest in result.manifests} == {"visible"}


def test_unreadable_manifest_file_makes_scan_incomplete(tmp_path, monkeypatch):
    scan_root = tmp_path / "manifests"
    path = _manifest_file(
        tmp_path,
        "manifests/feature/manifest.json",
        _valid_manifest("feature", "unreadable"),
    )
    real_read_text = Path.read_text

    def guarded(self, *args, **kwargs):
        if self == path:
            raise PermissionError("denied")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded)

    result = discover_manifests([scan_root], repo_root=tmp_path)

    assert result.scan_complete is False
    assert any(
        item.startswith("manifest_unreadable:") and str(path) in item
        for item in result.limitations
    )


def test_skipped_directories_are_not_traversed(tmp_path):
    _manifest_file(
        tmp_path,
        "manifests/__pycache__/manifest.json",
        _valid_manifest("feature", "cached"),
    )
    _manifest_file(
        tmp_path,
        "manifests/node_modules/manifest.json",
        _valid_manifest("feature", "vendored"),
    )
    _manifest_file(
        tmp_path,
        "manifests/real/manifest.json",
        _valid_manifest("feature", "real"),
    )

    result = discover_manifests([tmp_path / "manifests"], repo_root=tmp_path)

    assert result.scan_complete is True
    assert {manifest["id"] for manifest in result.manifests} == {"real"}


def test_manifest_discovery_order_is_deterministic(tmp_path):
    _manifest_file(
        tmp_path,
        "manifests/b/manifest.json",
        _valid_manifest("feature", "b"),
    )
    _manifest_file(
        tmp_path,
        "manifests/a/manifest.json",
        _valid_manifest("feature", "a"),
    )
    _manifest_file(
        tmp_path,
        "manifests/a/nested/manifest.json",
        _valid_manifest("feature", "a-nested"),
    )

    result = discover_manifests([tmp_path / "manifests"], repo_root=tmp_path)

    assert [manifest["id"] for manifest in result.manifests] == ["a", "a-nested", "b"]


def test_symlinked_manifest_directory_is_not_traversed(tmp_path):
    scan_root = tmp_path / "manifests"
    scan_root.mkdir()
    outside = tmp_path / "outside"
    _manifest_file(outside, "manifest.json", _valid_manifest("feature", "outside"))
    _manifest_file(
        tmp_path,
        "manifests/real/manifest.json",
        _valid_manifest("feature", "real"),
    )
    linked = scan_root / "linked"
    loop = scan_root / "loop"
    try:
        linked.symlink_to(outside, target_is_directory=True)
        loop.symlink_to(scan_root, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not supported on this filesystem")

    result = discover_manifests([scan_root], repo_root=tmp_path)

    assert result.scan_complete is True
    assert {manifest["id"] for manifest in result.manifests} == {"real"}
    assert not any(item.startswith("manifest_directory_unreadable:") for item in result.limitations)


def test_symlinked_manifest_file_is_still_read(tmp_path):
    scan_root = tmp_path / "manifests"
    scan_root.mkdir()
    outside_file = tmp_path / "outside_manifest.json"
    outside_file.write_text(
        json.dumps(_valid_manifest("feature", "linked")), encoding="utf-8"
    )
    link = scan_root / "manifest.json"
    try:
        link.symlink_to(outside_file)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not supported on this filesystem")

    result = discover_manifests([scan_root], repo_root=tmp_path)

    assert result.scan_complete is True
    assert {manifest["id"] for manifest in result.manifests} == {"linked"}


def test_broken_symlink_manifest_is_treated_as_absent(tmp_path):
    scan_root = tmp_path / "manifests"
    missing = scan_root / "missing"
    missing.mkdir(parents=True)
    broken = missing / "manifest.json"
    try:
        broken.symlink_to(tmp_path / "does-not-exist.json")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not supported on this filesystem")

    result = discover_manifests([scan_root], repo_root=tmp_path)

    assert result.scan_complete is True
    assert result.manifests == ()
    assert not any("unreadable" in item for item in result.limitations)


def test_director_snapshot_surfaces_unreadable_sector_root(monkeypatch):
    from services.director.discovery import repository_root

    industries = repository_root() / "plugins" / "industries"
    real_iterdir = Path.iterdir

    def guarded(self):
        if self == industries:
            raise PermissionError("denied")
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", guarded)

    director = Director(supabase_client=None)
    snapshot = director.capability_registry_snapshot()

    assert snapshot["reconcile_status"] == "ok"
    assert any(
        item.startswith("sector_package_root_unreadable:")
        for item in snapshot["discovery"]["limitations"]
    )
    assert snapshot["discovery"]["imports_executed"] is False


def test_registry_keeps_discovery_limitations_visible(tmp_path, monkeypatch):
    industries = tmp_path / "plugins" / "industries"
    _sector_package(tmp_path, "pkg")
    real_iterdir = Path.iterdir

    def guarded(self):
        if self == industries:
            raise PermissionError("denied")
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", guarded)

    discovery = discover_manifests([tmp_path], repo_root=tmp_path)
    registry = build_capability_registry(
        discovered_manifests=discovery.manifests,
        discovery_limitations=discovery.limitations,
        now=_clock,
    )

    assert any(
        item.startswith("sector_package_root_unreadable:")
        for item in registry["discovery"]["limitations"]
    )
    assert registry["discovery"]["imports_executed"] is False
    assert registry["discovery"]["read_only"] is True


# ── /catalog legacy credential path stays global types only ────────────────

def _legacy_app(monkeypatch, *, master="master-legacy", service=None):
    monkeypatch.setenv("MASTER_API_TOKEN", master)
    if service:
        monkeypatch.setenv("PYTHON_SERVICE_TOKEN", service)
    else:
        monkeypatch.delenv("PYTHON_SERVICE_TOKEN", raising=False)
    director = Director(supabase_client=None)
    return director, TestClient(create_app(director))


def test_catalog_legacy_master_token_without_context_is_global_types_only(monkeypatch):
    _, client = _legacy_app(monkeypatch)

    response = client.get(
        "/catalog?workspace_id=ws-any",
        headers={"Authorization": "Bearer master-legacy"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["catalog_scope"] == "global_type_catalog"
    assert body["tenant_inventory_included"] is False
    assert body["read_only"] is True
    assert body["can_execute"] is False
    assert "workspace_id" not in json.dumps(body["connectors"])


def test_catalog_legacy_without_credentials_is_rejected(monkeypatch):
    _, client = _legacy_app(monkeypatch)

    response = client.get("/catalog?workspace_id=ws-any")

    assert response.status_code in (401, 403, 503)
