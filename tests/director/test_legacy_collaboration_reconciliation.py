from copy import deepcopy
from types import SimpleNamespace

import pytest

from services.director.legacy_collaboration_reconciliation import (
    LegacyCollaborationReconciliationConflict,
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


class FakeDB:
    def __init__(self, row, before_update=None):
        self.row = deepcopy(row)
        self.before_update = before_update
        self.update_count = 0

    def table(self, name):
        assert name == "director_collaboration_runs"
        return FakeQuery(self)


class FakeQuery:
    def __init__(self, db):
        self.db = db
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

    def execute(self):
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
