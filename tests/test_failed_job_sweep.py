"""Unit contract for the bounded failed-job sweep and its startup drain."""

from types import SimpleNamespace

import pytest

from services.failed_job_sweep import (
    drain_failed_automation_jobs,
    sweep_failed_automation_jobs,
)


class _RPC:
    def __init__(self, response):
        self.response = response

    def execute(self):
        return SimpleNamespace(data=self.response)


class _Client:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def rpc(self, name, params):
        self.calls.append((name, dict(params)))
        if not self._responses:
            raise AssertionError("unexpected extra sweep call")
        return _RPC(self._responses.pop(0))


class _JobService:
    def __init__(self, client):
        self.client = client

    def _require_client(self):
        return self.client


def _batch(**overrides):
    data = {
        "status": "completed",
        "requeued": [],
        "archived_and_removed": [],
        "protected_for_publish_reconciliation": [],
        "requeued_count": 0,
        "archived_count": 0,
        "protected_count": 0,
        "scanned_count": 0,
        "has_more": False,
        "next_cursor": None,
        "reason_counts": {},
    }
    data.update(overrides)
    return data


@pytest.mark.asyncio
async def test_sweep_uses_transactional_rpc_and_caps_batch_size():
    client = _Client([_batch(requeued_count=1, archived_count=1, protected_count=1, scanned_count=3)])

    result = await sweep_failed_automation_jobs(
        job_service=_JobService(client),
        batch_size=1000,
    )

    assert client.calls == [("sweep_failed_automation_jobs", {"p_batch_size": 100})]
    assert result["requeued_count"] == 1
    assert result["archived_count"] == 1
    assert result["protected_count"] == 1


@pytest.mark.asyncio
async def test_sweep_passes_forward_cursor_when_supplied():
    client = _Client([_batch()])

    await sweep_failed_automation_jobs(
        job_service=_JobService(client),
        batch_size=25,
        after={"updated_at": "2026-01-01T00:00:00+00:00", "id": "job_1"},
    )

    assert client.calls == [(
        "sweep_failed_automation_jobs",
        {
            "p_batch_size": 25,
            "p_after_updated_at": "2026-01-01T00:00:00+00:00",
            "p_after_id": "job_1",
        },
    )]


@pytest.mark.asyncio
async def test_sweep_ignores_incomplete_cursor():
    client = _Client([_batch()])

    await sweep_failed_automation_jobs(
        job_service=_JobService(client),
        batch_size=25,
        after={"updated_at": "2026-01-01T00:00:00+00:00"},
    )

    assert client.calls == [("sweep_failed_automation_jobs", {"p_batch_size": 25})]


@pytest.mark.asyncio
async def test_sweep_rejects_unexpected_rpc_result():
    client = _Client([{"status": "error"}])

    with pytest.raises(RuntimeError, match="failed_job_sweep_rpc_returned_unexpected_result"):
        await sweep_failed_automation_jobs(
            job_service=_JobService(client),
            batch_size=25,
        )


@pytest.mark.asyncio
async def test_drain_processes_more_than_one_batch_of_25():
    first = _batch(
        scanned_count=25,
        archived_count=25,
        has_more=True,
        next_cursor={"updated_at": "2026-01-01T00:00:00+00:00", "id": "job_25"},
        reason_counts={"archived:checkpoint_absent": 25},
    )
    second = _batch(
        scanned_count=25,
        archived_count=25,
        has_more=True,
        next_cursor={"updated_at": "2026-01-02T00:00:00+00:00", "id": "job_50"},
        reason_counts={"archived:checkpoint_absent": 25},
    )
    third = _batch(
        scanned_count=4,
        archived_count=4,
        has_more=False,
        reason_counts={"archived:checkpoint_absent": 4},
    )
    client = _Client([first, second, third])

    result = await drain_failed_automation_jobs(
        job_service=_JobService(client),
        batch_size=25,
    )

    assert len(client.calls) == 3
    assert [call[1]["p_batch_size"] for call in client.calls] == [25, 25, 25]
    assert "p_after_updated_at" not in client.calls[0][1]
    assert client.calls[1][1]["p_after_id"] == "job_25"
    assert client.calls[2][1]["p_after_id"] == "job_50"
    assert result["batches"] == 3
    assert result["scanned"] == 54
    assert result["archived"] == 54
    assert result["drained"] is True
    assert result["cursor"] is None
    assert result["reason_counts"] == {"archived:checkpoint_absent": 54}


@pytest.mark.asyncio
async def test_drain_stops_when_a_batch_makes_no_progress():
    stalled = _batch(scanned_count=0, has_more=True, next_cursor=None)
    client = _Client([stalled])

    result = await drain_failed_automation_jobs(
        job_service=_JobService(client),
        batch_size=25,
    )

    assert len(client.calls) == 1
    assert result["batches"] == 1
    assert result["drained"] is False


@pytest.mark.asyncio
async def test_drain_stops_on_protected_only_backlog_and_keeps_cursor():
    # A batch that only protects rows still advances the cursor, so the drain must
    # not busy-loop, and it must hand the cursor back for the next drain.
    only_protected = _batch(
        scanned_count=25,
        protected_count=25,
        has_more=True,
        next_cursor={"updated_at": "2026-01-03T00:00:00+00:00", "id": "job_25"},
        reason_counts={"protected:external_action_reconciliation": 25},
    )
    client = _Client([only_protected])

    result = await drain_failed_automation_jobs(
        job_service=_JobService(client),
        batch_size=25,
        max_batches=1,
    )

    assert len(client.calls) == 1
    assert result["protected"] == 25
    assert result["archived"] == 0
    assert result["drained"] is False
    assert result["cursor"] == {"updated_at": "2026-01-03T00:00:00+00:00", "id": "job_25"}


@pytest.mark.asyncio
async def test_drain_respects_batch_and_row_caps():
    def page(index):
        return _batch(
            scanned_count=25,
            archived_count=25,
            has_more=True,
            next_cursor={"updated_at": "2026-01-04T00:00:00+00:00", "id": f"job_{index}"},
        )

    client = _Client([page(1), page(2), page(3), page(4)])

    result = await drain_failed_automation_jobs(
        job_service=_JobService(client),
        batch_size=25,
        max_batches=2,
    )

    assert len(client.calls) == 2
    assert result["batches"] == 2
    assert result["scanned"] == 50
    assert result["drained"] is False

    client = _Client([page(1), page(2)])
    result = await drain_failed_automation_jobs(
        job_service=_JobService(client),
        batch_size=25,
        max_batches=10,
        max_rows=25,
    )

    assert len(client.calls) == 1
    assert result["scanned"] == 25


@pytest.mark.asyncio
async def test_drain_never_requeues_without_rpc_approval():
    """The Python layer must not invent status changes; it only reports RPC counts."""
    archived_only = _batch(
        scanned_count=2,
        archived_count=2,
        has_more=False,
        reason_counts={"archived:checkpoint_absent": 2},
    )
    client = _Client([archived_only])

    result = await drain_failed_automation_jobs(
        job_service=_JobService(client),
        batch_size=25,
    )

    assert result["requeued"] == 0
    assert result["archived"] == 2
    assert all(call[0] == "sweep_failed_automation_jobs" for call in client.calls)


@pytest.mark.asyncio
async def test_expired_unstarted_sweep_uses_service_role_rpc_and_age_guard():
    from services.failed_job_sweep import drain_expired_unstarted_scheduled_jobs

    client = _Client([_batch(
        archived_count=2,
        scanned_count=2,
        has_more=False,
        reason_counts={"archived:unstarted_schedule_expired_no_execution_evidence": 2},
    )])
    result = await drain_expired_unstarted_scheduled_jobs(
        job_service=_JobService(client),
        batch_size=1000,
        min_age_minutes=1,
    )

    assert client.calls == [(
        "sweep_expired_unstarted_scheduled_jobs",
        {"p_batch_size": 100, "p_min_age_minutes": 60},
    )]
    assert result["archived"] == 2
    assert result["drained"] is True


@pytest.mark.asyncio
async def test_expired_unstarted_sweep_respects_batch_cap_and_stops_on_no_progress():
    from services.failed_job_sweep import drain_expired_unstarted_scheduled_jobs

    first = _batch(
        archived_count=25,
        scanned_count=25,
        has_more=True,
        reason_counts={"archived:unstarted_schedule_expired_no_execution_evidence": 25},
    )
    second = _batch(scanned_count=0, has_more=True)
    client = _Client([first, second])

    result = await drain_expired_unstarted_scheduled_jobs(
        job_service=_JobService(client),
        batch_size=25,
        max_batches=5,
    )

    assert len(client.calls) == 2
    assert result["archived"] == 25
    assert result["drained"] is False


@pytest.mark.asyncio
async def test_expired_active_marker_uses_bounded_service_role_rpc():
    from services.failed_job_sweep import mark_expired_active_automation_jobs_stale

    client = _Client([_batch(marked_stale_count=3)])
    result = await mark_expired_active_automation_jobs_stale(
        job_service=_JobService(client),
        stale_minutes=1,
        batch_size=1000,
    )

    assert client.calls == [(
        "mark_expired_active_automation_jobs_stale",
        {"p_stale_minutes": 15, "p_batch_size": 100},
    )]
    assert result["marked_stale_count"] == 3


@pytest.mark.asyncio
async def test_abandoned_stale_drain_uses_service_role_rpc_and_cursor():
    from services.failed_job_sweep import drain_abandoned_pre_side_effect_stale_jobs

    client = _Client([
        _batch(
            archived=["pub_a"], archived_count=1, scanned_count=1,
            has_more=True,
            next_cursor={"updated_at": "2026-12-20T00:00:00+00:00", "id": "id_pub_a"},
        ),
        _batch(archived_count=0, scanned_count=0, has_more=False),
    ])
    result = await drain_abandoned_pre_side_effect_stale_jobs(
        job_service=_JobService(client),
        batch_size=25,
        max_batches=5,
    )

    assert [call[0] for call in client.calls] == [
        "sweep_abandoned_pre_side_effect_stale_jobs",
        "sweep_abandoned_pre_side_effect_stale_jobs",
    ]
    assert client.calls[0][1] == {"p_batch_size": 25}
    assert client.calls[1][1] == {
        "p_batch_size": 25,
        "p_after_updated_at": "2026-12-20T00:00:00+00:00",
        "p_after_id": "id_pub_a",
    }
    assert result["archived"] == 1
    assert result["drained"] is True


@pytest.mark.asyncio
async def test_abandoned_stale_drain_stops_when_a_batch_makes_no_progress():
    from services.failed_job_sweep import drain_abandoned_pre_side_effect_stale_jobs

    client = _Client([_batch(archived_count=0, protected_count=0, scanned_count=0, has_more=True)])
    result = await drain_abandoned_pre_side_effect_stale_jobs(
        job_service=_JobService(client),
        max_batches=10,
    )

    assert len(client.calls) == 1
    assert result["drained"] is False


@pytest.mark.asyncio
async def test_abandoned_stale_drain_aggregates_reasons_without_requeue():
    from services.failed_job_sweep import drain_abandoned_pre_side_effect_stale_jobs

    client = _Client([
        _batch(
            archived=["pub_a"], archived_count=1, protected_count=2, scanned_count=3,
            has_more=False,
            reason_counts={
                "archived:abandoned_before_external_action_no_dispatch_evidence": 1,
                "protected:external_action_evidence_present": 2,
            },
        ),
    ])
    result = await drain_abandoned_pre_side_effect_stale_jobs(job_service=_JobService(client))

    assert result["archived"] == 1
    assert result["protected"] == 2
    assert result["reason_counts"]["protected:external_action_evidence_present"] == 2
    assert result["drained"] is True
