"""Director stall-alarm sweep: opt-in, bounded, deduped, and authority-free."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

import pytest

from services.director.core import Director
from services.director.orchestration import store as store_module


def _ago(seconds: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


class FakeDurableStore:
    """Durable-store stand-in: the sweep only needs the guard surface."""

    durable = True

    def __init__(self) -> None:
        self.supabase = object()
        self.calls = []

    def _execute_with_retry(self, *_args, **_kwargs):  # pragma: no cover - guard only
        raise AssertionError("the stall alarm sweep must not write through the store")


class FakeMissionStore:
    def __init__(self, missions_by_workspace=None, waves=None, has_more=False, error=None):
        self.missions_by_workspace = missions_by_workspace or {}
        self.waves = waves or []
        self.has_more = has_more
        self.error = error
        self.calls = []

    async def list_workspace_missions(self, **kwargs):
        self.calls.append(("missions", kwargs))
        if self.error is not None:
            raise self.error
        return {
            "missions": list(self.missions_by_workspace.get(kwargs["workspace_id"], [])),
            "limit": kwargs["limit"],
            "offset": kwargs["offset"],
            "has_more": self.has_more,
        }

    async def list_workspace_worker_waves(self, **kwargs):
        self.calls.append(("waves", kwargs))
        if self.error is not None:
            raise self.error
        return {"waves": list(self.waves), "limit": kwargs["limit"], "has_more": False}


def _director(monkeypatch, mission_store, workspaces=("workspace-a",), flag="1"):
    monkeypatch.setenv("KDO_DIRECTOR_STALL_ALARM_ENABLED", flag)
    monkeypatch.setattr(
        store_module, "MissionRuntimeStore", lambda _store: mission_store
    )
    director = Director()
    director.store = FakeDurableStore()
    director._read_active_workspace_ids_for_supervision = lambda: list(workspaces)
    return director


def _stalled(mission_id: str, status: str = "running", stalled_for: float = 9000) -> dict:
    return {
        "mission_id": mission_id,
        "status": status,
        "created_at": _ago(stalled_for),
        "updated_at": _ago(stalled_for),
    }


def _raised_records(caplog) -> list[dict]:
    records = []
    for entry in caplog.records:
        message = entry.getMessage()
        if message.startswith("director_mission_stall_alarm_raised "):
            records.append(json.loads(message.split(" ", 1)[1]))
    return records


@pytest.mark.asyncio
async def test_sweep_is_disabled_by_default(monkeypatch):
    mission_store = FakeMissionStore()
    director = _director(monkeypatch, mission_store, flag="")
    assert await director._run_mission_stall_alarm_if_enabled() is None
    assert mission_store.calls == []
    assert director.mission_stall_alarm_snapshot() is None


@pytest.mark.asyncio
async def test_sweep_requires_the_durable_store(monkeypatch, caplog):
    monkeypatch.setenv("KDO_DIRECTOR_STALL_ALARM_ENABLED", "1")
    director = Director()
    with caplog.at_level(logging.WARNING):
        assert await director._run_mission_stall_alarm_if_enabled() is None
    assert "requires the durable Supabase Director store" in caplog.text


@pytest.mark.asyncio
async def test_sweep_raises_a_structured_alarm(monkeypatch, caplog):
    mission_store = FakeMissionStore({"workspace-a": [_stalled("m1")]})
    director = _director(monkeypatch, mission_store)

    with caplog.at_level(logging.WARNING):
        summary = await director._run_mission_stall_alarm_if_enabled()

    assert summary["status"] == "completed"
    assert summary["alarms_raised"] == 1
    assert summary["alarms_cleared"] == 0
    assert summary["active_alarm_count"] == 1
    assert summary["read_only"] is True
    assert summary["automatic_retry_permitted"] is False
    assert summary["execution_authority_granted"] is False
    assert summary["publish_authority_granted"] is False

    (record,) = _raised_records(caplog)
    assert record["event"] == "director.mission.stall_alarm.raised"
    assert record["alarm_code"] == "mission_progress_stalled"
    assert record["severity"] == "critical"
    assert record["mission_id"] == "m1"
    assert record["requires_operator_action"] is True
    assert record["automatic_retry_permitted"] is False
    assert "workspace-a" not in json.dumps(record)
    assert director.mission_stall_alarm_snapshot()["alarms_raised"] == 1
    # Read-only: the sweep never claims, dispatches, or writes.
    assert {call[0] for call in mission_store.calls} == {"missions", "waves"}


@pytest.mark.asyncio
async def test_second_sweep_dedupes_then_resolution_clears(monkeypatch, caplog):
    mission_store = FakeMissionStore({"workspace-a": [_stalled("m1")]})
    director = _director(monkeypatch, mission_store)

    with caplog.at_level(logging.INFO):
        first = await director._run_mission_stall_alarm_if_enabled()
        director._stall_alarm_last_attempt_monotonic = None
        second = await director._run_mission_stall_alarm_if_enabled()

        mission_store.missions_by_workspace = {
            "workspace-a": [{**_stalled("m1", stalled_for=5)}]
        }
        director._stall_alarm_last_attempt_monotonic = None
        third = await director._run_mission_stall_alarm_if_enabled()

    assert first["alarms_raised"] == 1
    assert second["alarms_raised"] == 0
    assert second["active_alarm_count"] == 1
    assert third["alarms_cleared"] == 1
    assert third["active_alarm_count"] == 0
    assert "director_mission_stall_alarm_cleared" in caplog.text


@pytest.mark.asyncio
async def test_a_truncated_read_never_clears_an_alarm(monkeypatch):
    mission_store = FakeMissionStore({"workspace-a": [_stalled("m1")]})
    director = _director(monkeypatch, mission_store)

    await director._run_mission_stall_alarm_if_enabled()
    mission_store.missions_by_workspace = {}
    mission_store.has_more = True
    director._stall_alarm_last_attempt_monotonic = None
    summary = await director._run_mission_stall_alarm_if_enabled()

    assert summary["alarms_cleared"] == 0
    assert summary["truncated_workspace_count"] == 1
    assert director._stall_alarm_ledgers["workspace-a"].active_alarm_ids == (
        "mission_progress_stalled:m1",
    )


@pytest.mark.asyncio
async def test_batch_rotation_does_not_clear_an_unread_workspace(monkeypatch):
    mission_store = FakeMissionStore(
        {
            "workspace-a": [_stalled("a1")],
            "workspace-b": [_stalled("b1")],
        }
    )
    director = _director(
        monkeypatch, mission_store, workspaces=("workspace-a", "workspace-b")
    )
    director.STALL_ALARM_BATCH_SIZE = 1

    first = await director._run_mission_stall_alarm_if_enabled()
    director._stall_alarm_last_attempt_monotonic = None
    second = await director._run_mission_stall_alarm_if_enabled()

    assert first["alarms_raised"] == 1
    assert second["alarms_raised"] == 1
    assert first["alarms_cleared"] == 0
    assert second["alarms_cleared"] == 0
    assert set(director._stall_alarm_ledgers) == {"workspace-a", "workspace-b"}


@pytest.mark.asyncio
async def test_cycle_window_skips_a_second_immediate_sweep(monkeypatch):
    mission_store = FakeMissionStore({"workspace-a": [_stalled("m1")]})
    director = _director(monkeypatch, mission_store)

    await director._run_mission_stall_alarm_if_enabled()
    calls_after_first = len(mission_store.calls)
    assert await director._run_mission_stall_alarm_if_enabled() is None
    assert len(mission_store.calls) == calls_after_first


@pytest.mark.asyncio
async def test_repeated_failures_open_the_circuit(monkeypatch):
    mission_store = FakeMissionStore(error=RuntimeError("simulated store outage"))
    director = _director(monkeypatch, mission_store)

    for _ in range(3):
        director._stall_alarm_last_attempt_monotonic = None
        assert await director._run_mission_stall_alarm_if_enabled() is not None

    assert director._stall_alarm_circuit_open is True
    calls_before = len(mission_store.calls)
    director._stall_alarm_last_attempt_monotonic = None
    assert await director._run_mission_stall_alarm_if_enabled() is None
    assert len(mission_store.calls) == calls_before


@pytest.mark.asyncio
async def test_no_active_workspaces_reports_no_alarm(monkeypatch):
    mission_store = FakeMissionStore()
    director = _director(monkeypatch, mission_store, workspaces=())

    summary = await director._run_mission_stall_alarm_if_enabled()

    assert summary["status"] == "no_active_workspaces"
    assert summary["active_alarm_count"] == 0
    assert mission_store.calls == []
