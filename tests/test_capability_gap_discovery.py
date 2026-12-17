"""Fleet-level capability gap aggregation."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest

from services.director.workforce.capability_gaps import aggregate_capability_gaps


@dataclass(frozen=True)
class _Gap:
    capability: str
    mission_id: str
    kind: str = "missing"
    blocking: bool = True
    task_ids: tuple[str, ...] = ()
    reason_codes: tuple[str, ...] = ()
    confidence: float = 0.5


def test_clusters_repeat_gaps_across_missions():
    gaps = [
        _Gap(capability="data_analyst", mission_id="m1", task_ids=("t1",)),
        _Gap(capability="data_analyst", mission_id="m2", task_ids=("t2",)),
        _Gap(capability="data_analyst", mission_id="m3", task_ids=("t3",)),
    ]

    report = aggregate_capability_gaps(gaps, workspace_id="workspace-a")

    assert len(report.clusters) == 1
    cluster = report.clusters[0]
    assert cluster.capability == "data_analyst"
    assert cluster.total_missions == 3
    assert cluster.blocking_missions == 3
    assert cluster.mission_ids == ("m1", "m2", "m3")
    assert cluster.task_ids == ("t1", "t2", "t3")
    assert cluster.recommended_action == "declare_capability_manifest"


def test_duplicate_gaps_for_one_mission_count_once():
    gaps = [
        _Gap(capability="data_analyst", mission_id="m1"),
        _Gap(capability="data_analyst", mission_id="m1"),
    ]

    report = aggregate_capability_gaps(gaps, workspace_id="workspace-a")

    assert report.clusters[0].total_missions == 1


def test_non_blocking_repeats_are_only_evaluated():
    gaps = [_Gap(capability="trend_scout", mission_id=f"m{index}", blocking=False) for index in range(3)]

    report = aggregate_capability_gaps(gaps, workspace_id="workspace-a")

    assert report.clusters[0].recommended_action == "evaluate_capability"
    assert report.blocking_clusters == ()


def test_single_non_blocking_gap_is_monitored():
    report = aggregate_capability_gaps(
        [_Gap(capability="trend_scout", mission_id="m1", blocking=False)], workspace_id="workspace-a"
    )

    assert report.clusters[0].recommended_action == "monitor"


def test_gap_without_capability_is_ignored_not_inferred():
    report = aggregate_capability_gaps(
        [_Gap(capability="", mission_id="m1"), _Gap(capability="data_analyst", mission_id="m2")],
        workspace_id="workspace-a",
    )

    assert report.total_gaps == 2
    assert report.ignored_gaps == 1
    assert [cluster.capability for cluster in report.clusters] == ["data_analyst"]


def test_gap_without_mission_identity_is_ignored():
    report = aggregate_capability_gaps([_Gap(capability="data_analyst", mission_id="")], workspace_id="workspace-a")

    assert report.ignored_gaps == 1
    assert report.clusters == ()


def test_ordering_is_deterministic_blocking_first():
    gaps = [
        _Gap(capability="zeta", mission_id="m1", blocking=False),
        _Gap(capability="alpha", mission_id="m2", blocking=True),
        _Gap(capability="beta", mission_id="m3", blocking=True),
    ]

    report = aggregate_capability_gaps(gaps, workspace_id="workspace-a")

    assert [cluster.capability for cluster in report.clusters] == ["alpha", "beta", "zeta"]


def test_time_bounds_come_from_observation_timestamps():
    now = datetime(2026, 12, 17, tzinfo=UTC)
    gaps = [_Gap(capability="data_analyst", mission_id="m1"), _Gap(capability="data_analyst", mission_id="m2")]

    report = aggregate_capability_gaps(
        gaps,
        workspace_id="workspace-a",
        now=now,
        observed_at={"m1": now - timedelta(days=2), "m2": now},
    )

    cluster = report.clusters[0]
    assert cluster.first_seen == now - timedelta(days=2)
    assert cluster.last_seen == now


def test_reason_codes_are_merged_and_sorted():
    gaps = [
        _Gap(capability="data_analyst", mission_id="m1", reason_codes=("b",)),
        _Gap(capability="data_analyst", mission_id="m2", reason_codes=("a", "b")),
    ]

    report = aggregate_capability_gaps(gaps, workspace_id="workspace-a")

    assert report.clusters[0].reason_codes == ("a", "b")


def test_workspace_is_required():
    with pytest.raises(ValueError):
        aggregate_capability_gaps([], workspace_id="")


def test_operator_view_is_advisory_only():
    report = aggregate_capability_gaps([_Gap(capability="data_analyst", mission_id="m1")], workspace_id="workspace-a")

    view = report.to_operator_view()

    assert view["authority"] == "advisory_only"
    assert view["blocking_clusters"] == 1
    assert view["clusters"][0]["capability"] == "data_analyst"
