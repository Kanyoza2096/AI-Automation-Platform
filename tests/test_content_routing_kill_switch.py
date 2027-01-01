"""Regression tests for the global content-routing kill switch.

The flag is enabled by default. An explicit falsy value is a safe hold. A
malformed value (for example a typo of ``false``) must fail closed rather than
silently continuing, and must be surfaced through the flag-status helper.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from services.content_routing import (
    PUBLISHING_ENABLED_ENV,
    ROUTING_FLAG,
    content_publishing_enabled,
    director_content_routing_enabled,
    director_content_routing_flag_status,
    evaluate_brand_content_eligibility,
)


def _active_brand():
    return SimpleNamespace(id="brand-a", workspace_id="workspace-a", status="active")


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on", "enabled", " true "])
def test_truthy_values_enable(monkeypatch, value):
    monkeypatch.setenv(ROUTING_FLAG, value)
    assert director_content_routing_enabled() is True
    assert director_content_routing_flag_status() == "enabled"


@pytest.mark.parametrize("value", ["0", "false", "FALSE", "no", "off", "disabled"])
def test_falsy_values_disable(monkeypatch, value):
    monkeypatch.setenv(ROUTING_FLAG, value)
    assert director_content_routing_enabled() is False
    assert director_content_routing_flag_status() == "disabled"


def test_unset_defaults_to_enabled(monkeypatch):
    monkeypatch.delenv(ROUTING_FLAG, raising=False)
    assert director_content_routing_enabled() is True
    assert director_content_routing_flag_status() == "enabled"


@pytest.mark.parametrize("value", ["flase", "nope", "tru", "2", "enabled?"])
def test_malformed_values_fail_closed(monkeypatch, value):
    monkeypatch.setenv(ROUTING_FLAG, value)
    assert director_content_routing_enabled() is False
    assert director_content_routing_flag_status() == "invalid"


def test_malformed_flag_holds_active_brand(monkeypatch):
    monkeypatch.setenv(ROUTING_FLAG, "flase")
    decision = evaluate_brand_content_eligibility(
        _active_brand(), workspace_id="workspace-a", entry_point="test",
    )
    assert decision.eligible is False
    assert decision.reason_code == "director_content_routing_disabled"


def test_legacy_false_keeps_shared_safe_hold_when_new_flag_is_unset(monkeypatch):
    monkeypatch.delenv(PUBLISHING_ENABLED_ENV, raising=False)
    monkeypatch.setenv(ROUTING_FLAG, "false")

    assert content_publishing_enabled() is False


def test_explicit_new_flag_can_enable_routine_route_despite_legacy_director_hold(monkeypatch):
    monkeypatch.setenv(ROUTING_FLAG, "false")
    monkeypatch.setenv(PUBLISHING_ENABLED_ENV, "true")

    assert content_publishing_enabled() is True
