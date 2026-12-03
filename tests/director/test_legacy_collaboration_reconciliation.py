from copy import deepcopy
from types import SimpleNamespace

import pytest

from services.director.legacy_collaboration_reconciliation import (
    LegacyCollaborationReconciliationConflict,
    load_legacy_collaboration_run_assessment,
    reconcile_legacy_collaboration_run,
)


def _recoverable_run(*, comparison_status="available", recommendation_status="available"):
    run_id = "run-1"
    consultations = []
    for engine in ("meta", "ooda"):
        attempt_id = f"{run_id}:consultation:{engine}"
        consultations.append({
            "engine": engine,
            "status": "completed",
            "attempt_id": attempt_id,
            "attempt_status": "result_persisted",
            "gateway_correlation_id": attempt_id,
            "sources": {"partial": False},
            "follow_up_questions": [],
            "follow_up_responses": [],
        })
    comparison_id = f"{run_id}:comparison"
    recommendation_id = f"{run_id}:recommendation"
    synthesis_id = f"{run_id}:final-synthesis"
    return {
        "id": run_id,
        "workspace_id": "ws-a",
        "requested_engines": ["meta", "ooda"],
        "status": "running",
        "consultations": consultations,
        "synthesis": None,
        "synthesis_provider": None,
        "synthesis_model": None,
        "started_at": "2026-12-01T09:00:00Z",
        "completed_at": None,
        "evidence_summary": {
            "phase": "interrupted_unknown",
            "interruption": {"classification": "outcome_unknown", "reason_code": "simulated_restart"},
            "comparison_attempt": {"attempt_id": comparison_id, "status": "result_persisted"},
            "comparison": {
                "status": comparison_status,
                "gateway_correlation_id": comparison_id,
                "recovery_attempt_status": "not_attempted",
            },
            "recommendation_attempt": {"attempt_id": recommendation_id, "status": "result_persisted"},
            "recommendation": {
                "status": recommendation_status,
                "gateway_correlation_id": recommendation_id,
                "recovery_attempt_status": "not_attempted",
            },
            "synthesis_attempt": {"attempt_id": synthesis_id, "status": "result_persisted"},
            "final_synthesis": {
                "text": "Persisted advisory synthesis.",
                "provider": "openrouter",
                "model": "openrouter/free",
                "gateway_correlation_id": synthesis_id,
            },
        },
    }


def _attempt_receipts(row):
    run_id = row["id"]
    workspace_id = row["workspace_id"]
    summary = row["evidence_summary"]
    required = []
    for item in row.get("consultations", []):
        attempt_id = item.get("attempt_id")
        if attempt_id:
            required.append((attempt_id, item.get("gateway_correlation_id")))
        for key in ("follow_up_questions", "follow_up_responses"):
            for exchange in item.get(key) or []:
                for attempt_key, request_key in (
                    ("question_attempt_id", "question_correlation_id"),
                    ("answer_attempt_id", "answer_correlation_id"),
                ):
                    if exchange.get(attempt_key):
                        required.append((exchange[attempt_key], exchange.get(request_key)))
    for marker_key, result_key, recovery_stage in (
        ("comparison_attempt", "comparison", "evidence_comparison"),
        ("recommendation_attempt", "recommendation", "director_recommendation"),
        ("synthesis_attempt", "final_synthesis", None),
    ):
        marker = summary.get(marker_key) or {}
        stage_result = summary.get(result_key) or {}
        attempt_id = marker.get("attempt_id")
        if not attempt_id:
            continue
        request_id = stage_result.get("gateway_correlation_id")
        if recovery_stage and stage_result.get("recovery_attempt_status") == "result_persisted":
            required.append((attempt_id, None))
            required.append((f"{run_id}:{recovery_stage}:recovery", request_id))
        else:
            required.append((attempt_id, request_id))
    return [{
        "attempt_id": attempt_id,
        "workspace_id": workspace_id,
        "run_id": run_id,
        "state": "result_persisted",
        "result_payload": {"ok": True, "text": "durable"},
        "result_fingerprint": "a" * 64,
        "provider_request_id": request_id,
        "started_at": "2026-12-01T09:00:00Z",
    } for attempt_id, request_id in required]


class FakeDB:
    def __init__(self, row, before_update=None):
        self.row = deepcopy(row)
        self.attempt_receipts = _attempt_receipts(self.row)
        self.before_update = before_update
        self.update_count = 0

    def table(self, name):
        assert name in {"director_collaboration_runs", "director_collaboration_attempt_receipts"}
        return FakeQuery(self, name)


class FakeQuery:
    def __init__(self, db, table_name):
        self.db = db
        self.table_name = table_name
        self.filters = {}
        self.payload = None
        self.return_fields = None

    def select(self, fields):
        self.return_fields = fields
        return self

    def update(self, payload):
        self.payload = deepcopy(payload)
        return self

    def eq(self, key, value):
        self.filters[key] = value
        return self

    def limit(self, _value):
        return self

    def order(self, *_args, **_kwargs):
        return self

    def execute(self):
        if self.table_name == "director_collaboration_attempt_receipts":
            rows = [
                deepcopy(item) for item in self.db.attempt_receipts
                if all(item.get(key) == value for key, value in self.filters.items())
            ]
            return SimpleNamespace(data=rows)

        row = self.db.row
        if any(row.get(key) != value for key, value in self.filters.items()):
            return SimpleNamespace(data=[])

        if self.payload is None:
            return SimpleNamespace(data=[deepcopy(row)])

        if self.db.before_update:
            callback = self.db.before_update
            self.db.before_update = None
            callback(row)

        if any(row.get(key) != value for key, value in self.filters.items()):
            return SimpleNamespace(data=[])

        row.update(deepcopy(self.payload))
        self.db.update_count += 1
        return SimpleNamespace(data=[{
            "id": row["id"],
            "status": row["status"],
            "completed_at": row["completed_at"],
        }])


async def _inline_db_call(operation):
    return operation()


@pytest.mark.asyncio
async def test_reconciler_finalizes_only_already_persisted_completed_result():
    db = FakeDB(_recoverable_run())
    result = await reconcile_legacy_collaboration_run(
        db, workspace_id="ws-a", run_id="run-1", db_call=_inline_db_call
    )
    assert result["reconciled"] is True
    assert result["status"] == "completed"
    assert result["idempotent"] is False
    assert db.update_count == 1
    assert db.row["synthesis"] == "Persisted advisory synthesis."
    assert db.row["synthesis_provider"] == "openrouter"
    assert db.row["evidence_summary"]["reconciliation"]["provider_replay"] is False
    assert db.row["evidence_summary"]["interruption"]["classification"] == "reconciled_from_persisted_results"


@pytest.mark.asyncio
async def test_reconciler_finalizes_known_partial_result_as_partial():
    db = FakeDB(_recoverable_run(comparison_status="unavailable"))
    result = await reconcile_legacy_collaboration_run(
        db, workspace_id="ws-a", run_id="run-1", db_call=_inline_db_call
    )
    assert result["reconciled"] is True
    assert result["status"] == "partial"
    assert db.row["status"] == "partial"


@pytest.mark.asyncio
async def test_reconciler_holds_unknown_attempt_without_mutating_or_replaying():
    row = _recoverable_run()
    row["evidence_summary"].pop("final_synthesis")
    db = FakeDB(row)
    result = await reconcile_legacy_collaboration_run(
        db, workspace_id="ws-a", run_id="run-1", db_call=_inline_db_call
    )
    assert result["reconciled"] is False
    assert result["recovery_assessment"]["classification"] == "outcome_unknown"
    assert db.update_count == 0
    assert db.row["status"] == "running"


@pytest.mark.asyncio
async def test_reconciler_is_idempotent_for_already_finalized_run():
    db = FakeDB(_recoverable_run())

    first = await reconcile_legacy_collaboration_run(
        db, workspace_id="ws-a", run_id="run-1", db_call=_inline_db_call
    )
    second = await reconcile_legacy_collaboration_run(
        db, workspace_id="ws-a", run_id="run-1", db_call=_inline_db_call
    )

    assert first["reconciled"] is True
    assert second["reconciled"] is False
    assert second["idempotent"] is True
    assert second["status"] == "completed"
    assert db.update_count == 1


@pytest.mark.asyncio
async def test_reconciler_accepts_concurrent_winner_after_scoped_reread():
    row = _recoverable_run()

    def concurrent_finalize(current):
        current["status"] = "completed"
        current["completed_at"] = "2026-12-01T09:01:00Z"
        current["synthesis"] = current["evidence_summary"]["final_synthesis"]["text"]

    db = FakeDB(row, before_update=concurrent_finalize)
    result = await reconcile_legacy_collaboration_run(
        db, workspace_id="ws-a", run_id="run-1", db_call=_inline_db_call
    )
    assert result["reconciled"] is False
    assert result["idempotent"] is True
    assert result["status"] == "completed"
    assert db.update_count == 0


@pytest.mark.asyncio
async def test_reconciler_never_reads_or_updates_another_workspace():
    db = FakeDB(_recoverable_run())
    with pytest.raises(LookupError):
        await reconcile_legacy_collaboration_run(
            db, workspace_id="ws-b", run_id="run-1", db_call=_inline_db_call
        )
    assert db.update_count == 0



@pytest.mark.asyncio
async def test_reconciler_holds_run_when_attempt_receipt_is_missing():
    db = FakeDB(_recoverable_run())
    db.attempt_receipts = []
    result = await reconcile_legacy_collaboration_run(
        db, workspace_id="ws-a", run_id="run-1", db_call=_inline_db_call
    )
    assert result["reconciled"] is False
    assert result["recovery_assessment"]["classification"] == "outcome_unknown"
    assert db.update_count == 0


@pytest.mark.asyncio
async def test_reconciler_holds_unknown_provider_attempt_without_mutation():
    db = FakeDB(_recoverable_run())
    db.attempt_receipts[0]["state"] = "outcome_unknown"
    db.attempt_receipts[0]["result_payload"] = None
    result = await reconcile_legacy_collaboration_run(
        db, workspace_id="ws-a", run_id="run-1", db_call=_inline_db_call
    )
    assert result["reconciled"] is False
    assert result["recovery_assessment"]["classification"] == "outcome_unknown"
    assert db.update_count == 0


@pytest.mark.asyncio
async def test_assessment_uses_durable_receipts_to_expose_recoverable_run():
    db = FakeDB(_recoverable_run())

    assessment = await load_legacy_collaboration_run_assessment(
        db, workspace_id="ws-a", run_id="run-1", db_call=_inline_db_call
    )

    assert assessment["classification"] == "recoverable_completed"
    assert assessment["recovery_action"] == "finalize_persisted_result"
    assert assessment["safe_to_replay"] is False
    assert db.update_count == 0


@pytest.mark.asyncio
async def test_assessment_without_durable_receipts_remains_unknown():
    db = FakeDB(_recoverable_run())
    db.attempt_receipts = []

    assessment = await load_legacy_collaboration_run_assessment(
        db, workspace_id="ws-a", run_id="run-1", db_call=_inline_db_call
    )

    assert assessment["classification"] == "outcome_unknown"
    assert assessment["recovery_action"] == "hold_for_authoritative_reconciliation"
    assert db.update_count == 0


@pytest.mark.asyncio
async def test_assessment_never_reads_another_workspace():
    db = FakeDB(_recoverable_run())

    with pytest.raises(LookupError):
        await load_legacy_collaboration_run_assessment(
            db, workspace_id="ws-b", run_id="run-1", db_call=_inline_db_call
        )

    assert db.update_count == 0


@pytest.mark.asyncio
async def test_collaboration_assess_route_considers_durable_attempt_receipts(monkeypatch):
    import json

    from api.routers import ai_chat
    from api.v1_models import AIChatRequest

    db = FakeDB(_recoverable_run())

    async def inline_db_call(operation):
        return operation()

    async def workspace_id(_request):
        return "ws-a"

    monkeypatch.setattr(ai_chat, "_conversation_db", lambda: db)
    monkeypatch.setattr(ai_chat, "_db_call", inline_db_call)
    monkeypatch.setattr(ai_chat, "require_workspace", workspace_id)

    body = AIChatRequest(
        message="Assess this collaboration run.",
        context={
            "operation": "collaboration_assess",
            "engine": "director",
            "collaboration_id": "run-1",
        },
    )
    response = await ai_chat.ai_chat(
        body,
        SimpleNamespace(state=SimpleNamespace()),
        audit_log=None,
        _auth=True,
        _rate=None,
    )
    payload = json.loads(response.body)

    assert response.status_code == 200
    assert payload["durable_attempt_receipts_considered"] is True
    assert payload["recovery_assessment"]["classification"] == "recoverable_completed"
    assert payload["read_only"] is True
    assert payload["execution_authority"] == "none"
    assert db.update_count == 0
