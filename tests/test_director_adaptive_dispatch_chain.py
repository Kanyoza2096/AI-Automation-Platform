"""Admission-to-assessment contract for adaptive Director dispatch.

``tests/test_director_adaptive_dispatch_integration.py`` proves the adaptive
route composes a bounded roster from *seeded* mission task payloads. It does not
prove the two seams either side of it:

* the per-task ``allowed_specialists`` a proposal declares survives the atomic
  admission RPC and lands unchanged in the canonical ``director_tasks.payload``;
* the assessment route re-reads that canonical payload and never widens it from
  the workspace-wide policy, and never executes or publishes anything.

This module closes those gaps in two lanes:

* deterministic route tests that run everywhere (no database), using the real
  proposal -> admission-plan -> canonical-payload contract;
* one real-PostgreSQL test, skipped unless ``DIRECTOR_ADAPTIVE_CHAIN_TEST_DSN``
  points at a *strictly local* disposable database: loopback host only
  (``127.0.0.1``/``::1``/``localhost``), the standard port, and a database name
  ending in ``_test``. That lane is destructive - it runs ``DROP SCHEMA IF
  EXISTS public CASCADE`` and rebuilds ``public`` - so the guard fails closed
  and is unit-tested below. It runs the actual
  ``persist_director_workspace_mission_admission`` RPC and then feeds the
  persisted payload back through the live assessment route.

Nothing here enables the feature flag by default: the flag is set per-test via
``monkeypatch`` only, and every assertion checks that no execution, publish or
external-action authority is produced.
"""
from __future__ import annotations

import copy
import hashlib
import os
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote, urlparse

import pytest
from fastapi.testclient import TestClient

from services.director.orchestration import AdapterRegistry, MissionOrchestrationRuntime
from services.director.orchestration.state_machine import MissionStateMachine
from services.director.scheduled_mission_admission import (
    build_workspace_mission_plan,
    evaluate_scheduled_mission_admission,
)
from tests.test_director_mission_runtime import FakeNativeAdapter, MemoryMissionStore
from tests.workforce_support import workspace_manifest

WORKSPACE_ID = "workspace-chain"
MISSION_ID = "mission_chain"
PROPOSAL_ID = "sched_prop_chain"
REQUEST_ID = "request_chain"
BRAND_ID = "brand-chain"
POLICY_REVISION = 3

KB_TASK_ID = "task-kb-retrieve"
DRAFT_TASK_ID = "task-draft-text"

KB_PAIR = ("knowledge_base", "knowledge.retrieve_brand_material")
DRAFT_PAIR = ("content_drafting", "content.draft_text")
RESEARCH_PAIR = ("content_intelligence", "research.analyze")

DSN = os.environ.get("DIRECTOR_ADAPTIVE_CHAIN_TEST_DSN")
ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = (
    ROOT / "migrations" / "215_director_workspace_mission_admission_contract.sql",
    ROOT / "migrations" / "216_director_atomic_workspace_mission_admission.sql",
    ROOT / "migrations" / "228_director_manual_content_admission_policy.sql",
    ROOT / "migrations" / "235_director_admission_task_inputs_preview.sql",
)


class _WorkspaceAdapter(FakeNativeAdapter):
    scope_type = "workspace"


# ── Upstream contract: proposal -> admission plan -> canonical payload ──────


def _policy() -> dict:
    return {
        "schema_version": "kdo.director.mission-admission-policy.v1",
        "enabled": True,
        "auto_admit_actions": ["scheduled_content_research"],
        "approval_modes": {
            "scheduled_content_research": "none",
            "content_publish": "dual",
        },
        "max_estimated_tokens": 6000,
        "max_tasks": 6,
        "allowed_specialists": [
            {"engine_id": KB_PAIR[0], "capability": KB_PAIR[1]},
            {"engine_id": DRAFT_PAIR[0], "capability": DRAFT_PAIR[1]},
            # Deliberately granted workspace-wide. Composition must still not
            # attach it to a task that did not authorise it.
            {"engine_id": RESEARCH_PAIR[0], "capability": RESEARCH_PAIR[1]},
        ],
    }


def _proposal() -> dict:
    return {
        "schema_version": "kdo.director.scheduled-content-mission-proposal.v1",
        "proposal_id": PROPOSAL_ID,
        "request_id": REQUEST_ID,
        "workspace_id": WORKSPACE_ID,
        "brand_id": BRAND_ID,
        "status": "review_required",
        "authority": "none",
        "advisory_only": True,
        "mission_admitted": False,
        "execution_started": False,
        "agents_spawned": False,
        "external_actions_authorized": False,
        "plan_summary": {"summary": "Draft one Knowledge-Base-grounded caption."},
        "tasks": [
            {
                "task_id": KB_TASK_ID,
                "title": "Retrieve brand material",
                "description": "Retrieve the brand Knowledge Base material.",
                "engine_id": KB_PAIR[0],
                "capability": KB_PAIR[1],
                "depends_on": [],
                "acceptance_criteria": ["Source excerpt recorded"],
                "estimated_tokens": 900,
                "allowed_specialists": [
                    {"engine_id": KB_PAIR[0], "capability": KB_PAIR[1]}
                ],
            },
            {
                "task_id": DRAFT_TASK_ID,
                "title": "Draft the caption",
                "description": "Draft a text-only caption from the retrieved material.",
                "engine_id": DRAFT_PAIR[0],
                "capability": DRAFT_PAIR[1],
                "depends_on": [KB_TASK_ID],
                "acceptance_criteria": ["One text-only caption"],
                "estimated_tokens": 900,
                "allowed_specialists": [
                    {"engine_id": DRAFT_PAIR[0], "capability": DRAFT_PAIR[1]}
                ],
            },
        ],
    }


def _admission_plan(proposal: dict, policy: dict) -> dict:
    decision = evaluate_scheduled_mission_admission(
        workspace_id=proposal["workspace_id"], proposal=proposal, policy=policy
    )
    assert decision["decision"] == "auto_admit"
    assert decision["execution_authority_granted"] is False
    return build_workspace_mission_plan(
        workspace_id=proposal["workspace_id"],
        proposal=proposal,
        admission_decision=decision,
    )


def _canonical_task_id(workspace_id: str, mission_id: str, task_id: str) -> str:
    """Mirror the RPC's deterministic canonical id derivation."""
    digest = hashlib.md5(
        f"{workspace_id}|{mission_id}|{task_id}".encode("utf-8")
    ).hexdigest()
    return f"task_{digest}"


def _canonical_payloads(plan: dict) -> list[dict]:
    """Build canonical task payloads the way migration 216/235 writes them."""
    workspace = plan["workspace_id"]
    mission = plan["mission_id"]
    id_map = {
        task["task_id"]: _canonical_task_id(workspace, mission, task["task_id"])
        for task in plan["tasks"]
    }
    payloads = []
    for task in plan["tasks"]:
        payloads.append({
            "id": id_map[task["task_id"]],
            "workspace_id": workspace,
            "scope_type": "workspace",
            "mission_id": mission,
            "brand_id": plan["brand_id"],
            "status": "planned",
            "title": task["title"],
            "description": task["description"],
            "engine_id": task["engine_id"],
            "capability": task["capability"],
            "estimated_tokens": task["estimated_tokens"],
            "allowed_specialists": [dict(pair) for pair in task["allowed_specialists"]],
            "acceptance_criteria": list(task["acceptance_criteria"]),
            "depends_on": [id_map[value] for value in task["depends_on"]],
            "inputs_preview": {"brand_id": plan["brand_id"]},
            "authority": "none",
            "advisory_only": True,
            "execution_authority_granted": False,
            "external_actions_authorized": False,
        })
    return payloads


# ── Test harness ─────────────────────────────────────────────────────────────


def _store_from_payloads(
    payloads: list[dict],
    *,
    workspace_id: str = WORKSPACE_ID,
    mission_id: str = MISSION_ID,
    policy: dict | None = None,
    state_snapshot: dict | None = None,
) -> MemoryMissionStore:
    store = MemoryMissionStore()
    store.workspace_id = workspace_id
    store.mission_id = mission_id
    task_ids = [payload["id"] for payload in payloads]
    store.row = {
        "mission_id": mission_id,
        "scope_type": "workspace",
        "workspace_id": workspace_id,
        "version": 1,
        "status": "admitted",
        "phase": "admission",
        "task_ids": task_ids,
        "state_snapshot": copy.deepcopy(
            state_snapshot or MissionStateMachine.initial_state(task_ids)
        ),
    }
    store.task_id = task_ids[0]
    store.task = {
        "id": task_ids[0],
        "scope_type": "workspace",
        "workspace_id": workspace_id,
        "status": "planned",
        "payload": copy.deepcopy(payloads[0]),
    }
    store.extra_tasks = {}
    for payload in payloads[1:]:
        store.extra_tasks[payload["id"]] = {
            "id": payload["id"],
            "scope_type": "workspace",
            "workspace_id": workspace_id,
            "status": "planned",
            "payload": copy.deepcopy(payload),
        }
    store.workspace_admission_policy = copy.deepcopy(policy or _policy())
    return store


def _runtime(store: MemoryMissionStore):
    registry = AdapterRegistry()
    adapters = {
        "knowledge_base": _WorkspaceAdapter(
            "knowledge_base",
            "Knowledge Base material retrieved.",
            capability=KB_PAIR[1],
        ),
        "content_drafting": _WorkspaceAdapter(
            "content_drafting", "Draft completed.", capability=DRAFT_PAIR[1]
        ),
        "content_intelligence": _WorkspaceAdapter(
            "content_intelligence", "Research completed.", capability=RESEARCH_PAIR[1]
        ),
    }
    for adapter in adapters.values():
        registry.register(
            adapter,
            manifest=workspace_manifest(
                adapter.engine_id, tuple(sorted(adapter.capabilities))
            ),
        )
    runtime = MissionOrchestrationRuntime(
        store=store, adapters=registry, task_state_callback=lambda *args: None
    )
    return runtime, adapters


def _build_app(monkeypatch, runtime: MissionOrchestrationRuntime, *, adaptive_flag: bool = True):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    if adaptive_flag:
        monkeypatch.setenv("KDO_DIRECTOR_WORKFORCE_ADAPTIVE_DISPATCH_ENABLED", "true")
    else:
        monkeypatch.delenv(
            "KDO_DIRECTOR_WORKFORCE_ADAPTIVE_DISPATCH_ENABLED", raising=False
        )
    from services.director import Director, create_app

    app = create_app(Director(supabase_client=None))

    @app.middleware("http")
    async def canonical_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id=WORKSPACE_ID,
            principal_id="trusted-operator-1",
            principal_type="human",
            auth_method="supabase_jwt",
            role="owner",
            species_privileges=False,
            platform_role=None,
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    app.state.director_mission_runtime = runtime
    return app


def _assess_body(store: MemoryMissionStore, **overrides) -> dict:
    payload = {
        "task_ids": list(store.row["task_ids"]),
        "idempotency_prefix": "swp_chain_1",
        "correlation_id": "corr-chain-1",
        "adaptive_roster": True,
    }
    payload.update(overrides)
    return payload


def _post_assess(client: TestClient, body: dict):
    return client.post(
        f"/missions/{MISSION_ID}/orchestration/swarm/assess",
        headers={"Authorization": "Bearer valid-user-session"},
        json=body,
    )


def _adaptive_chain(monkeypatch):
    """Full deterministic chain: proposal -> plan -> canonical -> route."""
    policy = _policy()
    plan = _admission_plan(_proposal(), policy)
    payloads = _canonical_payloads(plan)
    store = _store_from_payloads(payloads, policy=policy)
    runtime, adapters = _runtime(store)
    app = _build_app(monkeypatch, runtime)
    return store, payloads, adapters, TestClient(app)


# ── Deterministic route contracts ───────────────────────────────────────────


def test_canonical_allowed_specialists_are_reloaded_and_composed_exactly(monkeypatch):
    store, payloads, adapters, client = _adaptive_chain(monkeypatch)

    # The canonical payload the route will reload carries the proposal's pairs
    # unchanged, and never the workspace-wide research pair.
    canonical_pairs = {
        item["engine_id"]: item["allowed_specialists"] for item in payloads
    }
    assert canonical_pairs[KB_PAIR[0]] == [
        {"engine_id": KB_PAIR[0], "capability": KB_PAIR[1]}
    ]
    assert canonical_pairs[DRAFT_PAIR[0]] == [
        {"engine_id": DRAFT_PAIR[0], "capability": DRAFT_PAIR[1]}
    ]

    response = _post_assess(client, _assess_body(store))
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["roster_source"] == "adaptive"
    assert payload["validation"]["status"] == "VALIDATED"
    assert payload["execution_started"] is False
    assert payload["external_action_authority_granted"] is False
    assert payload["canonical_task_state_changed"] is False

    composed = {
        (item["task_id"], item["engine_id"], item["capability"])
        for item in payload["agents"].values()
    }
    assert composed == {
        (store.row["task_ids"][0], KB_PAIR[0], KB_PAIR[1]),
        (store.row["task_ids"][1], DRAFT_PAIR[0], DRAFT_PAIR[1]),
    }
    # Knowledge-Base-only content path: no external research engine, no provider
    # call, and the agents are registered advisory assignments only.
    assert "content_intelligence" not in {engine for _, engine, _ in composed}
    assert not any(capability.startswith("research.") for _, _, capability in composed)
    assert all(adapter.calls == [] for adapter in adapters.values())
    for item in payload["agents"].values():
        assert item["status"] == "spawned"
        assert "contribution" not in item
        assert "result" not in item

    # Assessment must not rewrite the canonical allowlist it just read.
    reloaded = {
        task_id: row["payload"]["allowed_specialists"]
        for task_id, row in {
            store.task_id: store.task,
            **{task_id: row for task_id, row in store.extra_tasks.items()},
        }.items()
    }
    assert reloaded[store.row["task_ids"][0]] == [
        {"engine_id": KB_PAIR[0], "capability": KB_PAIR[1]}
    ]
    assert reloaded[store.row["task_ids"][1]] == [
        {"engine_id": DRAFT_PAIR[0], "capability": DRAFT_PAIR[1]}
    ]


def test_empty_task_allowlist_is_explicit_hold_not_widened_by_workspace_policy(monkeypatch):
    policy = _policy()
    plan = _admission_plan(_proposal(), policy)
    payloads = _canonical_payloads(plan)
    # The workspace policy grants the drafting pair, but the task itself does
    # not. Composition must hold instead of borrowing the policy grant.
    payloads[1]["allowed_specialists"] = []
    store = _store_from_payloads(payloads, policy=policy)
    runtime, adapters = _runtime(store)

    response = _post_assess(
        TestClient(_build_app(monkeypatch, runtime)), _assess_body(store)
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["accepted"] is False
    assert payload["status"] == "capability_gap_hold"
    assert "role_outside_task_specialist_scope" in payload["reason_codes"]
    assert payload["requires_operator_attention"] is True
    assert payload["spawned_agents"] == []
    assert payload["execution_authority_granted"] is False
    assert payload["external_action_authority_granted"] is False
    assert store.events == []
    assert all(adapter.calls == [] for adapter in adapters.values())


def test_missing_task_allowlist_key_is_explicit_hold(monkeypatch):
    policy = _policy()
    plan = _admission_plan(_proposal(), policy)
    payloads = _canonical_payloads(plan)
    payloads[1].pop("allowed_specialists")
    store = _store_from_payloads(payloads, policy=policy)
    runtime, adapters = _runtime(store)

    response = _post_assess(
        TestClient(_build_app(monkeypatch, runtime)), _assess_body(store)
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["accepted"] is False
    assert payload["status"] == "capability_gap_hold"
    assert "role_outside_task_specialist_scope" in payload["reason_codes"]
    assert store.events == []
    assert all(adapter.calls == [] for adapter in adapters.values())


def test_adaptive_roster_cannot_be_combined_with_candidate_assignments(monkeypatch):
    store, _, _, client = _adaptive_chain(monkeypatch)
    body = _assess_body(
        store,
        candidate_assignments=[
            {
                "agent_id": "agent-chain",
                "task_id": store.row["task_ids"][0],
                "engine_id": KB_PAIR[0],
                "capability": KB_PAIR[1],
                "role": "Knowledge Base Retriever",
                "priority": 10,
                "estimated_tokens": 500,
            }
        ],
    )
    response = _post_assess(client, body)
    assert response.status_code == 422
    assert store.events == []


def test_assessment_only_never_executes_or_publishes(monkeypatch):
    store, _, adapters, _ = _adaptive_chain(monkeypatch)
    runtime, _ = _runtime(store)

    async def _forbidden(*_args, **_kwargs):
        raise AssertionError("assessment must not execute an engine or publish")

    for adapter in adapters.values():
        monkeypatch.setattr(adapter, "invoke", _forbidden)
    monkeypatch.setattr(runtime, "execute_agent", _forbidden)

    client = TestClient(_build_app(monkeypatch, runtime))
    response = _post_assess(client, _assess_body(store))
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["accepted"] is True
    assert payload["execution_started"] is False
    assert payload["external_action_authority_granted"] is False
    # Registration is not execution: two durable agent.spawned events only.
    assert [event["event_type"] for event in store.events] == [
        "agent.spawned",
        "agent.spawned",
    ]


def test_adaptive_flag_defaults_off(monkeypatch):
    monkeypatch.delenv(
        "KDO_DIRECTOR_WORKFORCE_ADAPTIVE_DISPATCH_ENABLED", raising=False
    )
    from services.director.workforce import adaptive_dispatch_enabled

    assert adaptive_dispatch_enabled() is False


# ── Worker-wave boundary re-validates the canonical allowlist ───────────────


@pytest.mark.asyncio
async def test_worker_wave_rejects_specialist_outside_canonical_allowed_specialists():
    from services.director.orchestration.runtime import MissionTaskNotReady

    policy = _policy()
    plan = _admission_plan(_proposal(), policy)
    payloads = _canonical_payloads(plan)
    # The canonical task payload authorises drafting only, so a persisted agent
    # bound elsewhere cannot execute it even if it reached registration.
    payloads[1]["allowed_specialists"] = [
        {"engine_id": RESEARCH_PAIR[0], "capability": RESEARCH_PAIR[1]}
    ]
    store = _store_from_payloads(payloads, policy=policy)
    runtime, _ = _runtime(store)

    with pytest.raises(
        MissionTaskNotReady, match="mission_task_advisory_specialist_not_allowed"
    ):
        await runtime.ensure_task_dependencies_ready(
            mission_id=MISSION_ID,
            workspace_id=WORKSPACE_ID,
            task_id=store.row["task_ids"][1],
        )


@pytest.mark.asyncio
async def test_worker_wave_accepts_exact_canonical_specialist_pair():
    policy = _policy()
    plan = _admission_plan(_proposal(), policy)
    payloads = _canonical_payloads(plan)
    store = _store_from_payloads(payloads, policy=policy)
    runtime, adapters = _runtime(store)

    context = await runtime.ensure_task_dependencies_ready(
        mission_id=MISSION_ID,
        workspace_id=WORKSPACE_ID,
        task_id=store.row["task_ids"][0],
    )
    assert isinstance(context, list)
    assert all(adapter.calls == [] for adapter in adapters.values())


# ── Real-PostgreSQL admission persistence lane ──────────────────────────────
#
# DESTRUCTIVE: this lane runs ``DROP SCHEMA IF EXISTS public CASCADE`` and
# rebuilds ``public``. It must only ever touch a throwaway database on this
# machine. ``_disposable_dsn_parts`` is the single gate deciding whether the lane
# may run; it fails closed (returns ``None``) for anything it cannot prove safe.
# The unit tests below pin every acceptance and rejection rule.

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_DISPOSABLE_DB_SUFFIX = "_test"
_STANDARD_POSTGRES_PORT = 5432


def _disposable_dsn_parts(dsn: str | None) -> dict[str, object] | None:
    """Return psycopg connect kwargs for a strictly local disposable database.

    Returns ``None`` unless every check passes, so the destructive lane is
    skipped rather than run against an uncertain target:

    * scheme is ``postgres``/``postgresql`` (keyword/value and other forms are
      rejected);
    * no query string, parameters or fragment, because libpq URI parameters can
      override host/port/dbname and smuggle in a remote target;
    * hostname is exactly ``127.0.0.1``, ``::1`` or ``localhost``; empty,
      ``0.0.0.0``, remote and Unix-socket forms are rejected;
    * the port, if given, is the standard ``5432`` (a nonstandard port can be an
      SSH tunnel to a remote server);
    * the database name is a single path segment ending in ``_test`` with a
      non-empty stem.

    Connection kwargs are returned instead of the raw DSN so the caller never
    hands an unparsed string (and its potential query overrides) to libpq.
    """
    if not dsn:
        return None
    try:
        parsed = urlparse(dsn)
    except ValueError:
        return None
    if parsed.scheme not in {"postgres", "postgresql"}:
        return None
    if parsed.params or parsed.query or parsed.fragment:
        return None
    host = (parsed.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is not None and port != _STANDARD_POSTGRES_PORT:
        return None
    dbname = parsed.path.lstrip("/")
    if not dbname or "/" in dbname:
        return None
    lowered = dbname.lower()
    if not lowered.endswith(_DISPOSABLE_DB_SUFFIX) or lowered == _DISPOSABLE_DB_SUFFIX:
        return None
    parts: dict[str, object] = {"host": host, "dbname": dbname, "connect_timeout": 10}
    if port is not None:
        parts["port"] = port
    if parsed.username:
        parts["user"] = unquote(parsed.username)
    if parsed.password is not None:
        parts["password"] = unquote(parsed.password)
    return parts


def _dsn_is_disposable() -> bool:
    return _disposable_dsn_parts(DSN) is not None


@pytest.mark.parametrize(
    "dsn, host, dbname",
    [
        ("postgresql://postgres:s3cret@127.0.0.1:5432/kdo_chain_test", "127.0.0.1", "kdo_chain_test"),
        ("postgres://user@localhost:5432/wave_test", "localhost", "wave_test"),
        ("postgresql://user@[::1]:5432/chain_test", "::1", "chain_test"),
        # No port is allowed and defaults to the standard port.
        ("postgresql://user@127.0.0.1/chain_test", "127.0.0.1", "chain_test"),
    ],
)
def test_disposable_dsn_guard_accepts_local_loopback_test_db(dsn, host, dbname):
    parts = _disposable_dsn_parts(dsn)
    assert parts is not None
    assert parts["host"] == host
    assert parts["dbname"] == dbname
    assert parts.get("port", _STANDARD_POSTGRES_PORT) == _STANDARD_POSTGRES_PORT


def test_disposable_dsn_guard_unquotes_credentials():
    parts = _disposable_dsn_parts("postgresql://u:p%40ss@127.0.0.1:5432/chain_test")
    assert parts is not None
    assert parts["user"] == "u"
    assert parts["password"] == "p@ss"


@pytest.mark.parametrize(
    "dsn",
    [
        # Missing / invalid input.
        None,
        "",
        "not a dsn",
        "postgresql://",
        "host=127.0.0.1 dbname=kdo_chain_test",
        # Remote host even though the database name contains "test".
        "postgresql://user:pw@db.remote.example:5432/kdo_chain_test",
        "postgresql://user:pw@10.0.0.5:5432/kdo_chain_test",
        "postgresql://user:pw@0.0.0.0:5432/kdo_chain_test",
        # Empty host / Unix socket forms.
        "postgresql:///kdo_chain_test",
        "postgresql:///kdo_chain_test?host=/var/run/postgresql",
        # Local host but the database name is not a disposable *_test name.
        "postgresql://user:pw@127.0.0.1:5432/kdo_chain",
        "postgresql://user:pw@127.0.0.1:5432/_test",
        "postgresql://user:pw@127.0.0.1:5432/test",
        "postgresql://user:pw@127.0.0.1:5432/contest",
        "postgresql://user:pw@127.0.0.1:5432/",
        "postgresql://user:pw@127.0.0.1:5432/kdo_chain_test/extra",
        # Query parameters can override host/dbname, so any query is rejected.
        "postgresql://user:pw@127.0.0.1:5432/kdo_chain_test?host=evil.example",
        "postgresql://user:pw@127.0.0.1:5432/kdo_chain_test?dbname=production",
        # Nonstandard or invalid ports.
        "postgresql://user:pw@127.0.0.1:5433/kdo_chain_test",
        "postgresql://user:pw@127.0.0.1:abc/kdo_chain_test",
        # Wrong scheme.
        "sqlite:///kdo_chain_test",
    ],
)
def test_disposable_dsn_guard_rejects_unsafe_dsn(dsn):
    assert _disposable_dsn_parts(dsn) is None


def test_dsn_is_disposable_reads_module_dsn_and_fails_closed(monkeypatch):
    import sys

    module = sys.modules[__name__]
    monkeypatch.setattr(module, "DSN", None)
    assert module._dsn_is_disposable() is False
    monkeypatch.setattr(module, "DSN", "postgresql://u:p@db.remote.example/kdo_test")
    assert module._dsn_is_disposable() is False
    monkeypatch.setattr(module, "DSN", "postgresql://u:p@127.0.0.1:5432/kdo_test")
    assert module._dsn_is_disposable() is True


@pytest.mark.skipif(
    not _dsn_is_disposable(),
    reason="DIRECTOR_ADAPTIVE_CHAIN_TEST_DSN must point at a loopback *_test database",
)
def test_admission_rpc_persists_allowed_specialists_and_assessment_reloads_them(
    monkeypatch,
):
    import psycopg
    from psycopg.types.json import Jsonb

    policy = _policy()
    plan = _admission_plan(_proposal(), policy)
    proposal = _proposal()

    parts = _disposable_dsn_parts(DSN)
    if parts is None:  # pragma: no cover - the skipif above already guarantees this
        pytest.skip("DIRECTOR_ADAPTIVE_CHAIN_TEST_DSN is not a safe disposable database")

    with psycopg.connect(autocommit=True, **parts) as conn:
        conn.execute("DROP SCHEMA IF EXISTS public CASCADE")
        conn.execute("CREATE SCHEMA public")
        conn.execute("""
            DO $$ BEGIN
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='anon') THEN CREATE ROLE anon NOLOGIN; END IF;
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='authenticated') THEN CREATE ROLE authenticated NOLOGIN; END IF;
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='service_role') THEN CREATE ROLE service_role NOLOGIN; END IF;
            END $$;
        """)
        _bootstrap_admission_schema(conn)
        for migration in MIGRATIONS:
            conn.execute(migration.read_text(encoding="utf-8"), prepare=False)

        fingerprint = "b" * 64
        conn.execute(
            "INSERT INTO public.brands (id,workspace_id,slug,name,status)"
            " VALUES (%s,%s,%s,%s,'active')",
            (BRAND_ID, WORKSPACE_ID, "brand-chain-slug", "Brand Chain"),
        )
        conn.execute(
            "INSERT INTO public.director_scheduled_mission_requests"
            " (request_id,workspace_id,brand_id,request_fingerprint,status)"
            " VALUES (%s,%s,%s,%s,'proposal_ready')",
            (REQUEST_ID, WORKSPACE_ID, BRAND_ID, fingerprint),
        )
        conn.execute(
            "INSERT INTO public.director_scheduled_mission_proposals"
            " (proposal_id,request_id,workspace_id,brand_id,request_fingerprint,status,payload)"
            " VALUES (%s,%s,%s,%s,%s,'review_required',%s)",
            (
                PROPOSAL_ID,
                REQUEST_ID,
                WORKSPACE_ID,
                BRAND_ID,
                fingerprint,
                Jsonb(proposal),
            ),
        )
        conn.execute(
            "INSERT INTO public.director_workspace_admission_policies"
            " (workspace_id,policy,revision,updated_by) VALUES (%s,%s,%s,'owner-a')",
            (WORKSPACE_ID, Jsonb(policy), POLICY_REVISION),
        )

        result = conn.execute(
            "SELECT public.persist_director_workspace_mission_admission(%s,%s,%s,%s)",
            (WORKSPACE_ID, PROPOSAL_ID, POLICY_REVISION, Jsonb(plan)),
        ).fetchone()[0]
        assert result["persisted"] is True, result
        assert result["mission_id"] == plan["mission_id"]
        assert result["execution_authority_granted"] is False
        assert result["external_action_authority_granted"] is False

        rows = conn.execute(
            "SELECT id,payload FROM public.director_tasks ORDER BY id"
        ).fetchall()
        assert len(rows) == len(plan["tasks"])
        persisted = {row[1]["engine_id"]: row for row in rows}
        expected_by_engine = {
            task["engine_id"]: task["allowed_specialists"] for task in plan["tasks"]
        }
        for engine_id, task_pairs in expected_by_engine.items():
            cid, payload = persisted[engine_id]
            # Persisted unchanged: exactly one pair, identical to the plan and
            # therefore to the proposal task scope.
            assert payload["allowed_specialists"] == task_pairs
            assert payload["engine_id"] == payload["allowed_specialists"][0]["engine_id"]
            assert payload["capability"] == payload["allowed_specialists"][0]["capability"]
            assert cid == _canonical_task_id(
                WORKSPACE_ID, plan["mission_id"], next(
                    task["task_id"] for task in plan["tasks"]
                    if task["engine_id"] == engine_id
                )
            )

        mission_row = conn.execute(
            "SELECT task_ids,state_snapshot FROM public.director_missions WHERE mission_id=%s",
            (plan["mission_id"],),
        ).fetchone()
        assert mission_row is not None
        state_snapshot = mission_row[1]
        assert set(mission_row[0]) == {cid for cid, _ in persisted.values()}

        # Feed the actually-persisted payloads back through the live route.
        ordered_payloads = [persisted[engine][1] for engine in (KB_PAIR[0], DRAFT_PAIR[0])]
        store = _store_from_payloads(
            ordered_payloads,
            workspace_id=WORKSPACE_ID,
            mission_id=plan["mission_id"],
            policy=policy,
            state_snapshot=state_snapshot,
        )
        runtime, adapters = _runtime(store)
        app = _build_app(monkeypatch, runtime)

        body = _assess_body(store)
        response = TestClient(app).post(
            f"/missions/{plan['mission_id']}/orchestration/swarm/assess",
            headers={"Authorization": "Bearer valid-user-session"},
            json=body,
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["accepted"] is True
        assert payload["validation"]["status"] == "VALIDATED"
        composed = {
            (item["engine_id"], item["capability"])
            for item in payload["agents"].values()
        }
        assert composed == {KB_PAIR, DRAFT_PAIR}
        assert RESEARCH_PAIR not in composed
        assert all(adapter.calls == [] for adapter in adapters.values())
        assert payload["execution_started"] is False
        assert payload["external_action_authority_granted"] is False


def _bootstrap_admission_schema(conn) -> None:
    conn.execute("""
        CREATE TABLE public.director_strategic_plans (plan_id TEXT PRIMARY KEY);
        CREATE TABLE public.director_mission_admissions (
            workspace_id TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            plan_id TEXT NOT NULL,
            mission_id TEXT NOT NULL,
            request_fingerprint TEXT NOT NULL,
            task_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
            PRIMARY KEY (workspace_id, idempotency_key)
        );
        CREATE TABLE public.director_missions (
            mission_id TEXT PRIMARY KEY,
            scope_type TEXT NOT NULL,
            workspace_id TEXT,
            plan_id TEXT NOT NULL REFERENCES public.director_strategic_plans(plan_id),
            admission_idempotency_key TEXT,
            task_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
            status TEXT NOT NULL DEFAULT 'admitted',
            phase TEXT NOT NULL DEFAULT 'admission',
            version BIGINT NOT NULL DEFAULT 0,
            state_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT director_missions_scope_contract CHECK (
                (scope_type='workspace' AND workspace_id IS NOT NULL AND admission_idempotency_key IS NOT NULL)
                OR (scope_type='platform' AND workspace_id IS NULL AND admission_idempotency_key IS NULL)
            )
        );
        CREATE TABLE public.director_tasks (
            id TEXT PRIMARY KEY,
            workspace_id TEXT,
            scope_type TEXT NOT NULL,
            status TEXT NOT NULL,
            payload JSONB NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT director_tasks_scope_type_check CHECK (scope_type IN ('platform','workspace','legacy_unclassified')),
            CONSTRAINT director_tasks_workspace_scope_check CHECK (
                (scope_type='workspace' AND workspace_id IS NOT NULL AND btrim(workspace_id)<>'')
                OR (scope_type IN ('platform','legacy_unclassified') AND workspace_id IS NULL)
            )
        );
        CREATE TABLE public.director_mission_events (
            event_id TEXT PRIMARY KEY,
            mission_id TEXT NOT NULL,
            scope_type TEXT NOT NULL,
            workspace_id TEXT,
            sequence_number BIGINT NOT NULL,
            event_type TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            request_fingerprint TEXT NOT NULL,
            payload JSONB NOT NULL,
            UNIQUE (mission_id, sequence_number),
            UNIQUE (mission_id, idempotency_key)
        );
        CREATE TABLE public.director_scheduled_mission_requests (
            request_id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL,
            brand_id TEXT NOT NULL,
            request_fingerprint TEXT NOT NULL,
            status TEXT NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        CREATE TABLE public.director_scheduled_mission_proposals (
            proposal_id TEXT PRIMARY KEY,
            request_id TEXT NOT NULL UNIQUE,
            workspace_id TEXT NOT NULL,
            brand_id TEXT NOT NULL,
            request_fingerprint TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('review_required','blocked')),
            payload JSONB NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        CREATE TABLE public.director_workspace_admission_policies (
            workspace_id TEXT PRIMARY KEY,
            policy JSONB NOT NULL,
            revision BIGINT NOT NULL,
            updated_by TEXT NOT NULL
        );
        CREATE TABLE public.brands (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL,
            slug TEXT,
            name TEXT,
            status TEXT NOT NULL
        );
    """)
    conn.execute("""
        CREATE OR REPLACE FUNCTION public.append_director_mission_event(
            p_scope_type TEXT, p_workspace_id TEXT, p_mission_id TEXT,
            p_expected_version BIGINT, p_idempotency_key TEXT,
            p_request_fingerprint TEXT, p_event_type TEXT,
            p_actor_type TEXT, p_actor_id TEXT, p_recipient_type TEXT,
            p_recipient_id TEXT, p_task_id TEXT, p_message_id TEXT,
            p_thread_id TEXT, p_round_number INTEGER, p_correlation_id TEXT,
            p_payload JSONB, p_evidence_refs JSONB, p_status TEXT,
            p_phase TEXT, p_state_snapshot JSONB
        ) RETURNS JSONB LANGUAGE plpgsql AS $$
        DECLARE v_event_id TEXT := gen_random_uuid()::text;
        BEGIN
          INSERT INTO public.director_mission_events
            (event_id, mission_id, scope_type, workspace_id, sequence_number,
             event_type, idempotency_key, request_fingerprint, payload)
          VALUES (v_event_id, p_mission_id, p_scope_type, p_workspace_id,
                  p_expected_version+1, p_event_type, p_idempotency_key,
                  p_request_fingerprint, p_payload);
          UPDATE public.director_missions
             SET status=p_status, phase=p_phase, version=p_expected_version+1,
                 state_snapshot=p_state_snapshot, updated_at=now()
           WHERE mission_id=p_mission_id;
          RETURN jsonb_build_object('version',p_expected_version+1,'event_id',v_event_id);
        END $$;
    """)
