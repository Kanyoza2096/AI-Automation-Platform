"""Tests for the per-brand Scheduler-to-Director rollout boundary."""

from scheduler.brand_scheduler import _director_delegation_enabled_for_brand


def test_director_delegation_remains_disabled_without_global_flag(monkeypatch):
    monkeypatch.delenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED", raising=False)
    monkeypatch.setenv(
        "KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_BRAND_IDS",
        "brand-shipsandshrugs-550cb543",
    )

    assert not _director_delegation_enabled_for_brand("brand-shipsandshrugs-550cb543")


def test_director_delegation_requires_nonempty_exact_brand_allowlist(monkeypatch):
    monkeypatch.setenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED", "true")
    monkeypatch.delenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_BRAND_IDS", raising=False)

    assert not _director_delegation_enabled_for_brand("brand-shipsandshrugs-550cb543")
    assert not _director_delegation_enabled_for_brand("")


def test_director_delegation_allows_only_exact_allowlisted_brand_ids(monkeypatch):
    monkeypatch.setenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED", "true")
    monkeypatch.setenv(
        "KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_BRAND_IDS",
        " brand-shipsandshrugs-550cb543, ",
    )

    assert _director_delegation_enabled_for_brand("brand-shipsandshrugs-550cb543")
    assert not _director_delegation_enabled_for_brand("brand-growthbridge-virtual")
    assert not _director_delegation_enabled_for_brand("Ships & Shrugs")
