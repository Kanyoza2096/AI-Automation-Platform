from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from core.platform_state import (
    CapabilityState,
    EvidenceRef,
    ObserverObservation,
    PlatformStateSnapshot,
    Readiness,
    ServiceState,
)
from services.director.supervision.contracts import (
    ReceiptDisposition,
    ScopeType,
    SupervisorScope,
)
from services.director.supervision.observation_adapters import (
    ObservationBatchStatus,
    ObservationCompleteness,
    ObservationProvenance,
    PlatformStateObservationAdapter,
    TenantFacebookHealthObservationAdapter,
    WorkspaceMissionObservationAdapter,
)
from services.v69_integration_evidence import IntegrationEvidence, compute_evidence_hash


UTC = timezone.utc
NOW = datetime(2026, 12, 3, 8, 0, tzinfo=UTC)


class _PlatformReader:
    def __init__(self, snapshot=None, error=None):
        self.snapshot = snapshot
        self.error = error

    async def get_snapshot(self):
        if self.error:
            raise self.error
        return self.snapshot


def _platform_snapshot(*, revision=4, schema=2):
    evidence = EvidenceRef(
        source="health-monitor",
        observed_at=NOW - timedelta(minutes=1),
        source_version="hm-42",
        correlation_id="corr-health-42",
        reference="evidence:platform:42",
    )
    return PlatformStateSnapshot(
        scope_type="platform",
        scope_id="platform",
        revision=revision,
        schema_version=schema,
        updated_at=NOW,
        services=(
            ServiceState(
                service_id="api",
                owner="platform",
                readiness=Readiness.DEGRADED,
                observed_at=NOW - timedelta(minutes=1),
                source_version="service-v3",
                dependencies=(),
                capabilities=("api.read",),
                evidence=(evidence,),
                reason="latency",
            ),
            ServiceState(
                service_id="optional",
                owner="platform",
                readiness=Readiness.UNKNOWN,
                observed_at=None,
                source_version="none",
                dependencies=(),
                capabilities=(),
            ),
        ),
        capabilities=(
            CapabilityState(
                capability_id="api.read",
                owner_service="api",
                readiness=Readiness.DEGRADED,
                observed_at=NOW - timedelta(minutes=1),
                reason="latency",
            ),
        ),
        observer_observations=(
            ObserverObservation(
                service_id="api",
                observer_id="synthetic-probe",
                readiness=Readiness.HEALTHY,
                observed_at=NOW - timedelta(seconds=30),
                source_version="probe-7",
                evidence=(evidence,),
            ),
        ),
    )


@pytest.mark.asyncio
async def test_platform_adapter_reads_only_canonical_platform_snapshot_and_maps_states():
    adapter = PlatformStateObservationAdapter(_PlatformReader(_platform_snapshot()))
    scope = SupervisorScope(ScopeType.PLATFORM, "platform")

    batch = await adapter.read(scope, now=NOW)

    assert batch.status is ObservationBatchStatus.AVAILABLE
    assert batch.completeness is ObservationCompleteness.COMPLETE
    assert len(batch.observations) == 4
    service = next(item for item in batch.observations if item.source_id == "api" and item.source_type == "platform_state_snapshot")
    assert service.source_status == "degraded"
    assert service.status == "available"
    assert service.provenance is ObservationProvenance.NOT_APPLICABLE_BY_CONTRACT
    assert service.scope == scope and service.source_scope == scope
    assert service.evidence_refs == ("evidence:platform:42",)
    receipt = service.to_receipt(cycle_id="cycle-platform-1")
    assert receipt is not None
    assert receipt.disposition is ReceiptDisposition.ACCEPTED
    assert receipt.producer_id == "platform-state-store"


@pytest.mark.asyncio
async def test_platform_adapter_keeps_owner_unknown_but_accepts_timestamped_gap_evidence():
    base = _platform_snapshot()
    gap_evidence = EvidenceRef(
        source="health_monitor:owner_observation_gap",
        observed_at=NOW,
        source_version="platform-state-owner-gap-v1",
        reference="platform-state-owner-gap:owner_observation_missing:optional",
    )
    snapshot = replace(
        base,
        observer_observations=base.observer_observations + (
            ObserverObservation(
                service_id="optional",
                observer_id="health_monitor",
                readiness=Readiness.UNKNOWN,
                observed_at=NOW,
                source_version="platform-state-owner-gap-v1",
                evidence=(gap_evidence,),
            ),
        ),
    )

    batch = await PlatformStateObservationAdapter(_PlatformReader(snapshot)).read(
        SupervisorScope(ScopeType.PLATFORM, "platform"),
        now=NOW,
    )

    owner = next(
        item for item in batch.observations
        if item.source_type == "platform_state_snapshot"
        and item.source_id == "optional"
    )
    gap = next(
        item for item in batch.observations
        if item.source_type == "platform_state_snapshot"
        and item.source_id == "optional:health_monitor"
    )
    assert owner.status == "unknown"
    assert owner.observed_at is None
    assert owner.to_receipt(cycle_id="cycle-gap-1") is None
    assert gap.status == "unknown"
    assert gap.observed_at == NOW
    receipt = gap.to_receipt(cycle_id="cycle-gap-1")
    assert receipt is not None
    assert receipt.disposition is ReceiptDisposition.ACCEPTED
    assert receipt.evidence_refs == (
        "platform-state-owner-gap:owner_observation_missing:optional",
    )


@pytest.mark.asyncio
async def test_platform_adapter_distinguishes_missing_snapshot_from_failed_read():
    missing = await PlatformStateObservationAdapter(_PlatformReader()).read(
        SupervisorScope(ScopeType.PLATFORM, "platform"), now=NOW,
    )
    failed = await PlatformStateObservationAdapter(_PlatformReader(error=RuntimeError())).read(
        SupervisorScope(ScopeType.PLATFORM, "platform"), now=NOW,
    )

    assert missing.status is ObservationBatchStatus.UNKNOWN
    assert missing.diagnostics == ("platform_state_snapshot_missing",)
    assert failed.status is ObservationBatchStatus.UNAVAILABLE
    assert failed.diagnostics == ("platform_state_read_failed",)


@pytest.mark.asyncio
async def test_platform_adapter_quarantines_unsupported_schema_and_bounds_pages():
    invalid = await PlatformStateObservationAdapter(
        _PlatformReader(_platform_snapshot(schema=99))
    ).read(SupervisorScope(ScopeType.PLATFORM, "platform"), now=NOW)
    limited = await PlatformStateObservationAdapter(
        _PlatformReader(_platform_snapshot())
    ).read(SupervisorScope(ScopeType.PLATFORM, "platform"), limit=2, now=NOW)

    assert invalid.status is ObservationBatchStatus.FAILED
    assert invalid.quarantined_count == 1
    assert limited.status is ObservationBatchStatus.AVAILABLE
    assert len(limited.observations) == 2
    assert limited.completeness is ObservationCompleteness.PARTIAL
    assert limited.next_cursor == "2"


@pytest.mark.asyncio
async def test_platform_adapter_rejects_workspace_scope():
    adapter = PlatformStateObservationAdapter(_PlatformReader(_platform_snapshot()))
    with pytest.raises(ValueError, match="platform_scope"):
        await adapter.read(SupervisorScope(ScopeType.WORKSPACE, "ws-a"), now=NOW)


class _MissionStore:
    def __init__(self, missions, events_by_mission=None, *, list_error=None):
        self.missions = missions
        self.events_by_mission = events_by_mission or {}
        self.list_error = list_error
        self.calls = []

    async def list_workspace_missions(self, *, workspace_id, limit, offset):
        self.calls.append(("missions", workspace_id, limit, offset))
        if self.list_error:
            raise self.list_error
        rows = self.missions[offset:offset + limit]
        more = len(self.missions) > offset + limit
        return {
            "missions": rows,
            "limit": limit,
            "offset": offset,
            "has_more": more,
            "next_offset": offset + limit if more else None,
        }

    async def list_events(self, *, mission_id, scope_type, workspace_id=None, limit=100):
        self.calls.append(("events", mission_id, scope_type, workspace_id, limit))
        return list(self.events_by_mission.get(mission_id, []))[:limit]


def _mission(workspace_id="ws-a", mission_id="mission-1", version=2):
    return {
        "mission_id": mission_id,
        "scope_type": "workspace",
        "workspace_id": workspace_id,
        "plan_id": "plan-1",
        "task_ids": ["task-1"],
        "status": "active",
        "phase": "executing",
        "version": version,
        "created_at": (NOW - timedelta(hours=1)).isoformat(),
        "updated_at": (NOW - timedelta(minutes=2)).isoformat(),
    }


def _mission_event(workspace_id="ws-a", mission_id="mission-1", event_id="event-1", seq=1):
    return {
        "id": event_id,
        "event_id": event_id,
        "mission_id": mission_id,
        "scope_type": "workspace",
        "workspace_id": workspace_id,
        "sequence_number": seq,
        "event_type": "task.progress",
        "actor_type": "worker",
        "actor_id": "agent-1",
        "task_id": "task-1",
        "correlation_id": "corr-1",
        "created_at": (NOW - timedelta(minutes=3)).isoformat(),
        "evidence_refs": [{"id": "receipt-1"}, "https://example.com/private"],
        "message_body": "must not be copied into the normalized record",
    }


@pytest.mark.asyncio
async def test_workspace_mission_adapter_uses_trusted_workspace_and_sanitizes_events():
    store = _MissionStore(
        [_mission(version=1)],
        {"mission-1": [_mission_event()]},
    )
    adapter = WorkspaceMissionObservationAdapter(store, workspace_id="ws-a")
    scope = SupervisorScope(ScopeType.WORKSPACE, "ws-a")

    batch = await adapter.read(scope, now=NOW)

    assert batch.status is ObservationBatchStatus.AVAILABLE
    assert batch.completeness is ObservationCompleteness.COMPLETE
    assert len(batch.observations) == 2
    snapshot = next(item for item in batch.observations if item.source_type == "director_mission_snapshot")
    event = next(item for item in batch.observations if item.source_type == "director_mission_event")
    assert snapshot.source_scope == scope
    assert event.provenance is ObservationProvenance.NOT_APPLICABLE_BY_CONTRACT
    assert event.evidence_refs == ("receipt-1",)
    attrs = dict(event.attributes)
    assert attrs["event_type"] == "task.progress"
    assert "message_body" not in attrs
    assert store.calls[0] == ("missions", "ws-a", 10, 0)
    assert ("events", "mission-1", "workspace", "ws-a", 25) in store.calls
    assert event.to_receipt(cycle_id="cycle-ws-1").disposition is ReceiptDisposition.ACCEPTED


@pytest.mark.asyncio
async def test_workspace_mission_adapter_marks_event_history_partial_when_bounded():
    store = _MissionStore(
        [_mission(version=10)],
        {"mission-1": [_mission_event(seq=1)]},
    )
    batch = await WorkspaceMissionObservationAdapter(
        store, workspace_id="ws-a",
    ).read(
        SupervisorScope(ScopeType.WORKSPACE, "ws-a"),
        event_limit_per_mission=1,
        now=NOW,
    )

    assert batch.status is ObservationBatchStatus.AVAILABLE
    assert batch.completeness is ObservationCompleteness.PARTIAL
    assert "workspace_mission_event_page_capped" in batch.diagnostics
    assert "workspace_mission_event_history_incomplete" in batch.diagnostics


@pytest.mark.asyncio
async def test_workspace_mission_adapter_rejects_scope_mismatch_and_returns_partial_evidence():
    store = _MissionStore(
        [_mission(workspace_id="ws-other")],
        {},
    )
    batch = await WorkspaceMissionObservationAdapter(
        store, workspace_id="ws-a",
    ).read(SupervisorScope(ScopeType.WORKSPACE, "ws-a"), now=NOW)

    assert batch.status is ObservationBatchStatus.UNKNOWN
    assert batch.quarantined_count == 1
    assert batch.observations == ()
    assert batch.completeness is ObservationCompleteness.PARTIAL


@pytest.mark.asyncio
async def test_workspace_mission_adapter_empty_and_unavailable_are_distinct():
    empty = await WorkspaceMissionObservationAdapter(
        _MissionStore([]), workspace_id="ws-a",
    ).read(SupervisorScope(ScopeType.WORKSPACE, "ws-a"), now=NOW)
    unavailable = await WorkspaceMissionObservationAdapter(
        _MissionStore([], list_error=RuntimeError()), workspace_id="ws-a",
    ).read(SupervisorScope(ScopeType.WORKSPACE, "ws-a"), now=NOW)

    assert empty.status is ObservationBatchStatus.EMPTY
    assert unavailable.status is ObservationBatchStatus.UNAVAILABLE


@pytest.mark.asyncio
async def test_workspace_mission_adapter_rejects_cross_workspace_request():
    adapter = WorkspaceMissionObservationAdapter(_MissionStore([]), workspace_id="ws-a")
    with pytest.raises(ValueError, match="scope_mismatch"):
        await adapter.read(SupervisorScope(ScopeType.WORKSPACE, "ws-b"), now=NOW)


class _FakeQuery:
    def __init__(self, client, table):
        self.client = client
        self.table = table
        self.filters = []
        self.range_bounds = None
        self.limit_count = None
        self.ordering = None

    def select(self, _columns):
        return self

    def eq(self, key, value):
        self.filters.append((key, value))
        return self

    def order(self, key, desc=False):
        self.ordering = (key, desc)
        return self

    def range(self, start, end):
        self.range_bounds = (start, end)
        return self

    def limit(self, count):
        self.limit_count = count
        return self

    def execute(self):
        self.client.query_log.append((self.table, tuple(self.filters)))
        rows = list(self.client.tables.get(self.table, []))
        for key, value in self.filters:
            rows = [row for row in rows if row.get(key) == value]
        if self.ordering:
            key, desc = self.ordering
            rows.sort(key=lambda row: row.get(key) or "", reverse=desc)
        if self.range_bounds is not None:
            start, end = self.range_bounds
            rows = rows[start:end + 1]
        elif self.limit_count is not None:
            rows = rows[:self.limit_count]
        return SimpleNamespace(data=rows)


class _FakeSupabase:
    def __init__(self, tables):
        self.tables = tables
        self.query_log = []

    def table(self, table):
        return _FakeQuery(self, table)


def _facebook_rows(*, workspace_id="ws-a", observed_at=NOW - timedelta(minutes=1)):
    from uuid import uuid4

    evidence_id = "evidence-" + str(uuid4())
    observation_id = "observation-" + str(uuid4())
    connection_id = "connection-1"
    brand_id = "brand-1"
    account_id = "page-1"
    metadata = {"brand_id": brand_id, "social_account_id": account_id, "safe": True}
    evidence = IntegrationEvidence(
        evidence_id=evidence_id,
        workspace_id=workspace_id,
        connection_id=connection_id,
        connector_key="facebook",
        event_type="connector.health.observed",
        occurred_at=observed_at,
        outcome="healthy",
        reason_codes=(),
        action="",
        correlation_id=None,
        actor="system",
        provider="meta",
        connector_version="1.2.3",
        payload_fingerprint="a" * 64,
        metadata=metadata,
        previous_hash="",
        evidence_hash="",
    )
    payload = {
        "service": f"facebook:{connection_id}",
        "status": "healthy",
        "health_state": "healthy",
        "connection_id": connection_id,
        "social_account_id": account_id,
        "connector_key": "facebook",
        "provider": "meta",
        "connector_version": "1.2.3",
        "observation_id": observation_id,
        "evidence_id": evidence_id,
        "evidence_hash": compute_evidence_hash(evidence),
        "observed_at": observed_at.isoformat(),
        "workspace_id": workspace_id,
        "brand_id": brand_id,
        "_nerve": {
            "event_id": "event-1",
            "event_name": "connector.health.observed",
            "workspace_id": workspace_id,
            "brand_id": brand_id,
        },
    }
    event = {
        "id": "event-1",
        "event_type": "connector.health.observed",
        "payload": payload,
        "workspace_id": workspace_id,
        "brand_id": brand_id,
        "correlation_id": evidence_id,
        "created_at": observed_at.isoformat(),
        "provenance_envelope": {"version": 1, "signature": "synthetic"},
    }
    observation = {
        "id": observation_id,
        "workspace_id": workspace_id,
        "connection_id": connection_id,
        "connector_key": "facebook",
        "observed_at": observed_at.isoformat(),
        "health_state": "healthy",
        "evidence_ref": evidence_id,
    }
    evidence_row = {
        "evidence_id": evidence.evidence_id,
        "workspace_id": evidence.workspace_id,
        "connection_id": evidence.connection_id,
        "connector_key": evidence.connector_key,
        "event_type": evidence.event_type,
        "occurred_at": evidence.occurred_at.isoformat(),
        "outcome": evidence.outcome,
        "reason_codes": list(evidence.reason_codes),
        "action": evidence.action,
        "correlation_id": evidence.correlation_id,
        "actor": evidence.actor,
        "provider": evidence.provider,
        "connector_version": evidence.connector_version,
        "payload_fingerprint": evidence.payload_fingerprint,
        "metadata": dict(evidence.metadata),
        "previous_hash": evidence.previous_hash,
        "evidence_hash": compute_evidence_hash(evidence),
        "sequence_no": 1,
    }
    return event, observation, evidence_row


def _verifier(*, workspace_id="ws-a", brand_id="brand-1", producer_id="kdo-tenant-health-facebook"):
    def verify(envelope, **event):
        assert envelope["signature"] == "synthetic"
        assert event["event_name"] == "connector.health.observed"
        if event["workspace_id"] != workspace_id or event["brand_id"] != brand_id:
            raise ValueError("scope mismatch")
        if envelope.get("invalid"):
            raise ValueError("bad signature")
        return SimpleNamespace(
            producer=SimpleNamespace(
                producer_id=producer_id,
                producer_class="tenant_connector_health",
            ),
            workspace_id=workspace_id,
            brand_id=brand_id,
            actor=SimpleNamespace(subject_id="operator-1"),
        )
    return verify


@pytest.mark.asyncio
async def test_facebook_adapter_requires_verified_signature_and_exact_durable_receipts():
    event, observation, evidence = _facebook_rows()
    client = _FakeSupabase({
        "events": [event],
        "connector_health_observations": [observation],
        "integration_evidence": [evidence],
    })
    adapter = TenantFacebookHealthObservationAdapter(
        client,
        workspace_id="ws-a",
        provenance_verifier=_verifier(),
    )

    batch = await adapter.read(SupervisorScope(ScopeType.WORKSPACE, "ws-a"), now=NOW)

    assert batch.status is ObservationBatchStatus.AVAILABLE
    assert batch.completeness is ObservationCompleteness.COMPLETE
    assert len(batch.observations) == 1
    item = batch.observations[0]
    assert item.provenance is ObservationProvenance.VERIFIED
    assert item.producer_id == "kdo-tenant-health-facebook"
    assert item.source_version.startswith("connector:1.2.3:sequence:1:")
    assert item.evidence_refs[0] == evidence["evidence_id"]
    assert item.actor_id == "operator-1"
    receipt = item.to_receipt(cycle_id="cycle-facebook-1")
    assert receipt is not None
    assert receipt.disposition is ReceiptDisposition.ACCEPTED
    assert {value for key, value in client.query_log[0][1] if key == "workspace_id"} == {"ws-a"}


@pytest.mark.asyncio
async def test_facebook_adapter_quarantines_invalid_signature_and_does_not_trust_source_label():
    event, observation, evidence = _facebook_rows()
    event["provenance_envelope"]["invalid"] = True
    event["source_service"] = "kdo.tenant_facebook_health"
    client = _FakeSupabase({
        "events": [event],
        "connector_health_observations": [observation],
        "integration_evidence": [evidence],
    })
    batch = await TenantFacebookHealthObservationAdapter(
        client,
        workspace_id="ws-a",
        provenance_verifier=_verifier(),
    ).read(SupervisorScope(ScopeType.WORKSPACE, "ws-a"), now=NOW)

    assert batch.status is ObservationBatchStatus.UNKNOWN
    assert batch.observations == ()
    assert batch.quarantined_count == 1
    assert "facebook_event_provenance_invalid" in batch.diagnostics


@pytest.mark.asyncio
async def test_facebook_adapter_rejects_missing_receipt_and_evidence_hash_mutation():
    event, observation, evidence = _facebook_rows()
    missing = _FakeSupabase({"events": [event], "connector_health_observations": [], "integration_evidence": [evidence]})
    missing_batch = await TenantFacebookHealthObservationAdapter(
        missing, workspace_id="ws-a", provenance_verifier=_verifier(),
    ).read(SupervisorScope(ScopeType.WORKSPACE, "ws-a"), now=NOW)

    # Keep the health-state binding intact while mutating a field covered
    # by the durable evidence hash. This reaches hash recomputation rather
    # than being rejected earlier as an observation/evidence mismatch.
    evidence["payload_fingerprint"] = "b" * 64
    tampered = _FakeSupabase({
        "events": [event],
        "connector_health_observations": [observation],
        "integration_evidence": [evidence],
    })
    tampered_batch = await TenantFacebookHealthObservationAdapter(
        tampered, workspace_id="ws-a", provenance_verifier=_verifier(),
    ).read(SupervisorScope(ScopeType.WORKSPACE, "ws-a"), now=NOW)

    assert missing_batch.quarantined_count == 1
    assert "facebook_event_receipt_missing" in missing_batch.diagnostics
    assert tampered_batch.quarantined_count == 1
    assert "facebook_event_evidence_hash_recomputation_mismatch" in tampered_batch.diagnostics


@pytest.mark.asyncio
async def test_facebook_adapter_preserves_unknown_state_and_marks_stale_observation():
    event, observation, evidence = _facebook_rows(observed_at=NOW - timedelta(hours=1))
    event["payload"]["status"] = "unknown"
    event["payload"]["health_state"] = "unknown"
    observation["health_state"] = "unknown"
    evidence["outcome"] = "unknown"
    # Recompute a hash consistent with the changed durable evidence row.
    from services.v69_integration_evidence import IntegrationEvidence
    record = IntegrationEvidence(
        evidence_id=evidence["evidence_id"],
        workspace_id=evidence["workspace_id"],
        connection_id=evidence["connection_id"],
        connector_key=evidence["connector_key"],
        event_type=evidence["event_type"],
        occurred_at=datetime.fromisoformat(evidence["occurred_at"]),
        outcome=evidence["outcome"],
        reason_codes=tuple(evidence["reason_codes"]),
        action=evidence["action"],
        correlation_id=evidence["correlation_id"],
        actor=evidence["actor"],
        provider=evidence["provider"],
        connector_version=evidence["connector_version"],
        payload_fingerprint=evidence["payload_fingerprint"],
        metadata=evidence["metadata"],
        previous_hash=evidence["previous_hash"],
        evidence_hash="",
    )
    evidence["evidence_hash"] = compute_evidence_hash(record)
    event["payload"]["evidence_hash"] = evidence["evidence_hash"]
    client = _FakeSupabase({
        "events": [event],
        "connector_health_observations": [observation],
        "integration_evidence": [evidence],
    })
    adapter = TenantFacebookHealthObservationAdapter(
        client,
        workspace_id="ws-a",
        provenance_verifier=_verifier(),
        max_age_seconds=300,
    )

    batch = await adapter.read(SupervisorScope(ScopeType.WORKSPACE, "ws-a"), now=NOW)

    assert batch.status is ObservationBatchStatus.AVAILABLE
    assert batch.observations[0].source_status == "unknown"
    assert batch.observations[0].status == "stale"
    assert batch.observations[0].provenance is ObservationProvenance.VERIFIED


@pytest.mark.asyncio
async def test_facebook_adapter_unavailable_when_verifier_missing_and_empty_when_no_events():
    unavailable = await TenantFacebookHealthObservationAdapter(
        _FakeSupabase({"events": []}),
        workspace_id="ws-a",
        provenance_verifier=None,
    ).read(SupervisorScope(ScopeType.WORKSPACE, "ws-a"), now=NOW)
    empty = await TenantFacebookHealthObservationAdapter(
        _FakeSupabase({"events": []}),
        workspace_id="ws-a",
        provenance_verifier=_verifier(),
    ).read(SupervisorScope(ScopeType.WORKSPACE, "ws-a"), now=NOW)

    assert unavailable.status is ObservationBatchStatus.UNAVAILABLE
    assert empty.status is ObservationBatchStatus.EMPTY


@pytest.mark.asyncio
async def test_facebook_adapter_refuses_cross_workspace_scope_before_query():
    client = _FakeSupabase({"events": []})
    adapter = TenantFacebookHealthObservationAdapter(
        client, workspace_id="ws-a", provenance_verifier=_verifier(),
    )
    with pytest.raises(ValueError, match="scope_mismatch"):
        await adapter.read(SupervisorScope(ScopeType.WORKSPACE, "ws-b"), now=NOW)
    assert client.query_log == []
