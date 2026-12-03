from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from services.director.supervision.contracts import (
    AssessmentStatus,
    ObservationReceipt,
    ReceiptDisposition,
    ScopeType,
    SupervisorIdentity,
    SupervisorScope,
)
from services.director.supervision.observation_adapters import (
    NormalizedObservation,
    ObservationBatch,
    ObservationBatchStatus,
    ObservationCompleteness,
    ObservationProvenance,
)
from services.director.supervision.runner import (
    PersistentSupervisionCycleRunner,
    PersistentSupervisionRunnerError,
)


NOW = datetime(2026, 12, 3, 8, 0, tzinfo=timezone.utc)


def _identity(scope_type=ScopeType.WORKSPACE, scope_id="ws-a"):
    return SupervisorIdentity(
        SupervisorScope(scope_type, scope_id),
        "director-ambient",
        "supervision/v1",
    )


def _observation(
    *,
    scope,
    source="source-a",
    observation_id="obs-1",
    status="available",
    source_scope=None,
    provenance=ObservationProvenance.NOT_APPLICABLE_BY_CONTRACT,
):
    return NormalizedObservation(
        observation_id=observation_id,
        scope=scope,
        source_scope=source_scope or scope,
        source_type=source,
        source_id=f"{source}-id",
        source_version="version-1",
        observed_at=NOW - timedelta(seconds=10),
        read_at=NOW,
        status=status,
        source_status="healthy",
        producer_id=f"{source}-producer",
        contract_name=f"{source}/v1",
        provenance=provenance,
        evidence_refs=(f"evidence:{observation_id}",),
    )


def _batch(scope, *, source="source-a", observations=None, status=ObservationBatchStatus.AVAILABLE,
           completeness=ObservationCompleteness.COMPLETE, diagnostics=(), quarantined_count=0):
    return ObservationBatch(
        status=status,
        observations=tuple(observations or ()),
        source_version=f"{source}:revision:7",
        read_at=NOW,
        completeness=completeness,
        diagnostics=tuple(diagnostics),
        quarantined_count=quarantined_count,
    )


class _FakeAdapter:
    def __init__(self, batch, *, error=None):
        self.batch = batch
        self.error = error
        self.calls = []

    async def read(self, scope, **kwargs):
        self.calls.append((scope, kwargs))
        if self.error:
            raise self.error
        return self.batch


class _FakeStore:
    def __init__(self, aggregate=None, *, cycle=None, error=None, mark_error=None):
        self.aggregate = aggregate
        self.cycle = cycle
        self.error = error
        self.mark_error = mark_error
        self.calls = []
        self.unknown_marks = []

    async def load_state(self, identity, **kwargs):
        self.calls.append((identity, kwargs))
        if self.error:
            raise self.error
        if self.aggregate is None:
            return None
        return {"aggregate": self.aggregate, **({"cycle": self.cycle} if self.cycle is not None else {})}

    async def mark_cycle_unknown(self, **kwargs):
        self.unknown_marks.append(kwargs)
        if self.mark_error:
            raise self.mark_error
        return {
            "status": "outcome_unknown",
            "cycle_id": kwargs["cycle_id"],
            "version": kwargs["expected_version"] + 1,
        }


class _FakeCoordinator:
    def __init__(self):
        self.calls = []

    async def commit_observation_batch(self, **kwargs):
        self.calls.append(kwargs)
        return {
            "status": "committed",
            "cycle_id": kwargs["cycle_id"],
            "expected_version": kwargs["expected_version"],
            "receipts": len(kwargs["receipts"]),
        }


@pytest.mark.asyncio
async def test_platform_cycle_uses_only_platform_adapter_and_persists_advisory_receipts():
    identity = _identity(ScopeType.PLATFORM, "platform")
    scope = identity.scope
    platform = _FakeAdapter(_batch(
        scope,
        source="platform-state",
        observations=(_observation(scope=scope, source="platform-service"),),
    ))
    mission = _FakeAdapter(_batch(scope, source="must-not-read"))
    facebook = _FakeAdapter(_batch(scope, source="must-not-read"))
    store = _FakeStore({
        "supervisor_id": "director-ambient",
        "scope_type": "platform",
        "scope_id": "platform",
        "policy_version": "supervision/v1",
        "version": 7,
        "status": "complete",
    })
    coordinator = _FakeCoordinator()
    runner = PersistentSupervisionCycleRunner(
        store=store,
        platform_state=platform,
        workspace_missions=mission,
        facebook_health=facebook,
        coordinator=coordinator,
    )

    result = await runner.run_cycle(identity, now=NOW)

    assert result["status"] == "committed"
    assert platform.calls[0][0] == scope
    assert platform.calls[0][1]["limit"] == 100
    assert mission.calls == []
    assert facebook.calls == []
    call = coordinator.calls[0]
    assert call["expected_version"] == 7
    assert call["status"] is AssessmentStatus.COMPLETE
    assert len(call["receipts"]) == 1
    assert call["receipts"][0].scope == scope
    assert call["receipts"][0].disposition is ReceiptDisposition.ACCEPTED
    assert call["source_cursors"]["platform_state"].startswith("platform-state_revision_7")
    assert store.calls[0][1]["transition_limit"] == 1


@pytest.mark.asyncio
async def test_platform_read_limit_respects_configured_receipt_budget():
    identity = _identity(ScopeType.PLATFORM, "platform")
    platform = _FakeAdapter(_batch(
        identity.scope,
        source="platform-state",
        observations=(_observation(scope=identity.scope, source="one"),),
    ))
    coordinator = _FakeCoordinator()
    runner = PersistentSupervisionCycleRunner(
        store=_FakeStore(),
        platform_state=platform,
        coordinator=coordinator,
        max_receipts=7,
    )

    await runner.run_cycle(identity, now=NOW)

    assert platform.calls[0][1]["limit"] == 7



@pytest.mark.asyncio
async def test_workspace_cycle_uses_only_exact_workspace_adapters_and_merges_partial_status():
    identity = _identity()
    scope = identity.scope
    mission = _FakeAdapter(_batch(
        scope,
        source="workspace-missions",
        observations=(_observation(scope=scope, source="mission-event"),),
    ))
    facebook = _FakeAdapter(_batch(
        scope,
        source="facebook-health",
        status=ObservationBatchStatus.UNAVAILABLE,
        completeness=ObservationCompleteness.UNKNOWN,
        diagnostics=("facebook_provenance_verifier_missing",),
    ))
    platform = _FakeAdapter(_batch(scope, source="platform-should-not-run"))
    store = _FakeStore({
        "supervisor_id": "director-ambient",
        "scope_type": "workspace",
        "scope_id": "ws-a",
        "policy_version": "supervision/v1",
        "version": 2,
        "status": "partial",
    })
    coordinator = _FakeCoordinator()
    runner = PersistentSupervisionCycleRunner(
        store=store,
        platform_state=platform,
        workspace_missions=mission,
        facebook_health=facebook,
        coordinator=coordinator,
    )

    await runner.run_cycle(identity, now=NOW)

    assert platform.calls == []
    assert mission.calls[0][0] == scope
    assert facebook.calls[0][0] == scope
    assert all(call[0].scope_id == "ws-a" for call in (mission.calls + facebook.calls))
    call = coordinator.calls[0]
    assert call["expected_version"] == 2
    assert call["status"] is AssessmentStatus.PARTIAL
    assert len(call["receipts"]) == 1
    assert any("facebook_health.unavailable" in code for code in call["reason_codes"])
    assert any("facebook_health" in item for item in call["unknowns"])


@pytest.mark.asyncio
async def test_runner_fails_closed_when_supervisor_state_cannot_be_read():
    identity = _identity()
    platform = _FakeAdapter(_batch(identity.scope))
    store = _FakeStore(error=RuntimeError("database unavailable"))
    coordinator = _FakeCoordinator()
    runner = PersistentSupervisionCycleRunner(
        store=store, workspace_missions=platform, coordinator=coordinator,
    )

    with pytest.raises(PersistentSupervisionRunnerError, match="supervisor_state_read_unavailable"):
        await runner.run_cycle(identity, now=NOW)

    assert platform.calls == []
    assert coordinator.calls == []


@pytest.mark.asyncio
async def test_runner_uses_zero_version_only_when_supervisor_aggregate_is_absent():
    identity = _identity()
    mission = _FakeAdapter(_batch(
        identity.scope,
        observations=(_observation(scope=identity.scope),),
    ))
    coordinator = _FakeCoordinator()
    runner = PersistentSupervisionCycleRunner(
        store=_FakeStore(),
        workspace_missions=mission,
        coordinator=coordinator,
    )

    await runner.run_cycle(identity, now=NOW)

    assert coordinator.calls[0]["expected_version"] == 0


@pytest.mark.asyncio
async def test_runner_rejects_aggregate_with_wrong_scope_or_policy_before_source_read():
    identity = _identity()
    mission = _FakeAdapter(_batch(identity.scope))
    store = _FakeStore({
        "supervisor_id": "director-ambient",
        "scope_type": "workspace",
        "scope_id": "ws-other",
        "policy_version": "supervision/v1",
        "version": 4,
        "status": "partial",
    })
    coordinator = _FakeCoordinator()
    runner = PersistentSupervisionCycleRunner(
        store=store, workspace_missions=mission, coordinator=coordinator,
    )

    with pytest.raises(PersistentSupervisionRunnerError, match="identity_or_policy_mismatch"):
        await runner.run_cycle(identity, now=NOW)

    assert mission.calls == []
    assert coordinator.calls == []


@pytest.mark.asyncio
async def test_runner_preserves_unknown_and_stale_source_statuses_in_partial_assessment():
    identity = _identity()
    mission = _FakeAdapter(_batch(
        identity.scope,
        observations=(
            _observation(scope=identity.scope, observation_id="obs-unknown", status="unknown"),
            _observation(scope=identity.scope, observation_id="obs-stale", status="stale"),
        ),
    ))
    coordinator = _FakeCoordinator()
    runner = PersistentSupervisionCycleRunner(
        store=_FakeStore(), workspace_missions=mission, coordinator=coordinator,
    )

    await runner.run_cycle(identity, now=NOW)

    call = coordinator.calls[0]
    assert call["status"] is AssessmentStatus.PARTIAL
    assert len(call["receipts"]) == 2
    assert any("unknown" in item for item in call["unknowns"])
    assert any("stale" in item for item in call["unknowns"])


@pytest.mark.asyncio
async def test_runner_skips_source_reads_when_same_window_cycle_is_already_committed():
    identity = _identity()
    cycle_id, _ = PersistentSupervisionCycleRunner._cycle_identity(identity, NOW, 60)
    mission = _FakeAdapter(_batch(
        identity.scope,
        observations=(_observation(scope=identity.scope),),
    ))
    store = _FakeStore(
        {
            "supervisor_id": "director-ambient",
            "scope_type": "workspace",
            "scope_id": "ws-a",
            "policy_version": "supervision/v1",
            "version": 5,
            "status": "complete",
            "last_cycle_id": cycle_id,
        },
        cycle={
            "cycle_id": cycle_id,
            "status": "committed",
            "reserved_version": 4,
            "started_at": NOW.isoformat(),
        },
    )
    coordinator = _FakeCoordinator()
    runner = PersistentSupervisionCycleRunner(
        store=store,
        workspace_missions=mission,
        coordinator=coordinator,
        cycle_window_seconds=60,
    )

    result = await runner.run_cycle(identity, now=NOW + timedelta(seconds=20))

    assert result["status"] == "committed"
    assert result["reason_code"] == "cycle_window_already_recorded"
    assert result["observation_reads_performed"] is False
    assert mission.calls == []
    assert coordinator.calls == []


@pytest.mark.asyncio
async def test_runner_cycle_identity_is_idempotent_within_window_and_changes_after_window():
    identity = _identity()
    mission = _FakeAdapter(_batch(
        identity.scope,
        observations=(_observation(scope=identity.scope),),
    ))
    coordinator = _FakeCoordinator()
    runner = PersistentSupervisionCycleRunner(
        store=_FakeStore(), workspace_missions=mission, coordinator=coordinator,
        cycle_window_seconds=60,
    )

    first = await runner.run_cycle(identity, now=NOW)
    second = await runner.run_cycle(identity, now=NOW + timedelta(seconds=20))
    third = await runner.run_cycle(identity, now=NOW + timedelta(seconds=80))

    assert first["cycle_id"] == second["cycle_id"]
    assert first["cycle_id"] != third["cycle_id"]
    assert coordinator.calls[0]["idempotency_key"] == coordinator.calls[1]["idempotency_key"]
    assert coordinator.calls[0]["idempotency_key"] != coordinator.calls[2]["idempotency_key"]


@pytest.mark.asyncio
async def test_runner_caps_committed_receipts_and_marks_assessment_partial():
    identity = _identity()
    observations = tuple(
        _observation(scope=identity.scope, observation_id=f"obs-{i}")
        for i in range(3)
    )
    mission = _FakeAdapter(_batch(identity.scope, observations=observations))
    coordinator = _FakeCoordinator()
    runner = PersistentSupervisionCycleRunner(
        store=_FakeStore(), workspace_missions=mission, coordinator=coordinator,
        max_receipts=2,
    )

    await runner.run_cycle(identity, now=NOW)

    call = coordinator.calls[0]
    assert call["status"] is AssessmentStatus.PARTIAL
    assert len(call["receipts"]) == 2
    assert "observation_receipt_batch_capped" in call["unknowns"]


@pytest.mark.asyncio
async def test_runner_marks_duplicate_receipt_identity_partial_across_sources():
    identity = _identity()
    mission = _FakeAdapter(_batch(
        identity.scope,
        source="mission",
        observations=(_observation(scope=identity.scope, source="mission", observation_id="duplicate"),),
    ))
    facebook = _FakeAdapter(_batch(
        identity.scope,
        source="facebook",
        observations=(_observation(scope=identity.scope, source="facebook", observation_id="duplicate"),),
    ))
    coordinator = _FakeCoordinator()
    runner = PersistentSupervisionCycleRunner(
        store=_FakeStore(),
        workspace_missions=mission,
        facebook_health=facebook,
        coordinator=coordinator,
    )

    await runner.run_cycle(identity, now=NOW)

    call = coordinator.calls[0]
    assert call["status"] is AssessmentStatus.PARTIAL
    assert len(call["receipts"]) == 1
    assert any(code.endswith(".duplicate_observation_id") for code in call["unknowns"])


@pytest.mark.asyncio
async def test_runner_distinguishes_successful_empty_sources_from_failed_sources_without_claiming_complete():
    identity = _identity()
    mission = _FakeAdapter(_batch(
        identity.scope,
        source="workspace-missions",
        status=ObservationBatchStatus.EMPTY,
        completeness=ObservationCompleteness.COMPLETE,
    ))
    facebook = _FakeAdapter(_batch(
        identity.scope,
        source="facebook-health",
        status=ObservationBatchStatus.EMPTY,
        completeness=ObservationCompleteness.COMPLETE,
    ))
    coordinator = _FakeCoordinator()
    runner = PersistentSupervisionCycleRunner(
        store=_FakeStore(),
        workspace_missions=mission,
        facebook_health=facebook,
        coordinator=coordinator,
    )

    await runner.run_cycle(identity, now=NOW)

    call = coordinator.calls[0]
    assert call["status"] is AssessmentStatus.UNKNOWN
    assert call["receipts"] == ()
    assert any("workspace_missions.no_records_returned" == item for item in call["unknowns"])
    assert any("facebook_health.no_records_returned" == item for item in call["unknowns"])
    assert "workspace_missions.empty" in call["reason_codes"]
    assert "facebook_health.empty" in call["reason_codes"]


@pytest.mark.asyncio
async def test_runner_marks_assessment_partial_when_one_source_is_empty_and_another_has_evidence():
    identity = _identity()
    mission = _FakeAdapter(_batch(
        identity.scope,
        source="workspace-missions",
        status=ObservationBatchStatus.EMPTY,
        completeness=ObservationCompleteness.COMPLETE,
    ))
    facebook = _FakeAdapter(_batch(
        identity.scope,
        source="facebook-health",
        observations=(_observation(scope=identity.scope, source="facebook-health"),),
    ))
    coordinator = _FakeCoordinator()
    runner = PersistentSupervisionCycleRunner(
        store=_FakeStore(),
        workspace_missions=mission,
        facebook_health=facebook,
        coordinator=coordinator,
    )

    await runner.run_cycle(identity, now=NOW)

    call = coordinator.calls[0]
    assert call["status"] is AssessmentStatus.PARTIAL
    assert len(call["receipts"]) == 1
    assert "workspace_missions.no_records_returned" in call["unknowns"]


def _running_aggregate(*, status="running", version=3):
    return {
        "supervisor_id": "director-ambient",
        "scope_type": "workspace",
        "scope_id": "ws-a",
        "policy_version": "supervision/v1",
        "version": version,
        "status": status,
        "last_cycle_id": "cycle-running",
    }


def _running_cycle(*, status="running", started_at=None, reserved_version=3):
    return {
        "cycle_id": "cycle-running",
        "status": status,
        "reserved_version": reserved_version,
        "started_at": (started_at or NOW - timedelta(seconds=10)).isoformat(),
    }


@pytest.mark.asyncio
async def test_runner_leaves_a_fresh_running_cycle_untouched_and_does_not_start_another():
    identity = _identity()
    mission = _FakeAdapter(_batch(identity.scope))
    store = _FakeStore(
        _running_aggregate(),
        cycle=_running_cycle(started_at=NOW - timedelta(seconds=60)),
    )
    coordinator = _FakeCoordinator()
    runner = PersistentSupervisionCycleRunner(
        store=store,
        workspace_missions=mission,
        coordinator=coordinator,
        max_running_seconds=90,
    )

    result = await runner.run_cycle(identity, now=NOW)

    assert result["status"] == "running"
    assert result["reason_code"] == "supervisor_cycle_still_within_runtime_budget"
    assert result["provider_replay_performed"] is False
    assert mission.calls == []
    assert coordinator.calls == []
    assert store.unknown_marks == []


@pytest.mark.asyncio
async def test_runner_fences_expired_cycle_to_outcome_unknown_without_replaying_observations():
    identity = _identity()
    mission = _FakeAdapter(_batch(identity.scope))
    store = _FakeStore(
        _running_aggregate(version=7),
        cycle=_running_cycle(
            started_at=NOW - timedelta(seconds=120),
            reserved_version=7,
        ),
    )
    coordinator = _FakeCoordinator()
    runner = PersistentSupervisionCycleRunner(
        store=store,
        workspace_missions=mission,
        coordinator=coordinator,
        max_running_seconds=90,
    )

    result = await runner.run_cycle(identity, now=NOW)

    assert result["status"] == "outcome_unknown"
    assert result["cycle_id"] == "cycle-running"
    assert result["reason_code"] == "supervisor_cycle_runtime_budget_expired"
    assert result["provider_replay_performed"] is False
    assert store.unknown_marks == [{
        "identity": identity,
        "cycle_id": "cycle-running",
        "expected_version": 7,
        "reason_code": "supervisor_cycle_runtime_budget_expired",
    }]
    assert mission.calls == []
    assert coordinator.calls == []


@pytest.mark.asyncio
async def test_runner_blocks_new_work_when_previous_cycle_is_already_unknown():
    identity = _identity()
    mission = _FakeAdapter(_batch(identity.scope))
    store = _FakeStore(_running_aggregate(status="outcome_unknown"))
    coordinator = _FakeCoordinator()
    runner = PersistentSupervisionCycleRunner(
        store=store, workspace_missions=mission, coordinator=coordinator,
    )

    result = await runner.run_cycle(identity, now=NOW)

    assert result["status"] == "outcome_unknown"
    assert result["reason_code"] == "operator_reconciliation_required"
    assert mission.calls == []
    assert coordinator.calls == []


@pytest.mark.asyncio
async def test_runner_fails_closed_when_expired_cycle_cannot_be_fenced():
    identity = _identity()
    mission = _FakeAdapter(_batch(identity.scope))
    store = _FakeStore(
        _running_aggregate(),
        cycle=_running_cycle(started_at=NOW - timedelta(minutes=5)),
        mark_error=RuntimeError("database unavailable"),
    )
    coordinator = _FakeCoordinator()
    runner = PersistentSupervisionCycleRunner(
        store=store, workspace_missions=mission, coordinator=coordinator,
    )

    with pytest.raises(PersistentSupervisionRunnerError, match="could_not_be_fenced"):
        await runner.run_cycle(identity, now=NOW)

    assert len(store.unknown_marks) == 1
    assert mission.calls == []
    assert coordinator.calls == []


@pytest.mark.asyncio
async def test_runner_rejects_inconsistent_running_cycle_fence_metadata():
    identity = _identity()
    store = _FakeStore(
        _running_aggregate(version=3),
        cycle=_running_cycle(reserved_version=2),
    )
    runner = PersistentSupervisionCycleRunner(
        store=store, workspace_missions=_FakeAdapter(_batch(identity.scope)),
    )

    with pytest.raises(PersistentSupervisionRunnerError, match="state_inconsistent"):
        await runner.run_cycle(identity, now=NOW)

    assert store.unknown_marks == []
