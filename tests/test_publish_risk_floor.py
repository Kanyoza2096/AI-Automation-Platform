import pytest

from core.publish_authorization import (
    PublishRiskFloorError,
    apply_publish_risk_floor,
    derive_publish_risk_floor,
)


def test_plain_caller_risk_is_unaffected():
    assert apply_publish_risk_floor("low") == ("low", "trivial")
    assert apply_publish_risk_floor("trivial") == ("trivial", "trivial")


def test_machine_authored_content_cannot_be_trivial():
    assert apply_publish_risk_floor("trivial", ai_generated=True) == ("low", "low")


def test_caller_may_raise_but_never_lower():
    assert apply_publish_risk_floor("high", ai_generated=True) == ("high", "low")


def test_platform_fanout_and_scheduling_raise_the_floor():
    assert derive_publish_risk_floor(platform_count=3) == "low"
    assert derive_publish_risk_floor(scheduled=True) == "low"
    assert apply_publish_risk_floor("trivial", platform_count=2)[0] == "low"


def test_ai_generated_floor_is_configurable(monkeypatch):
    monkeypatch.setenv("KDO_PUBLISH_RISK_FLOOR_AI_GENERATED", "medium")
    assert apply_publish_risk_floor("trivial", ai_generated=True) == ("medium", "medium")


def test_invalid_floor_configuration_fails_closed(monkeypatch):
    monkeypatch.setenv("KDO_PUBLISH_RISK_FLOOR_AI_GENERATED", "nonsense")
    with pytest.raises(PublishRiskFloorError):
        derive_publish_risk_floor(ai_generated=True)


def test_invalid_requested_risk_is_rejected():
    with pytest.raises(PublishRiskFloorError):
        apply_publish_risk_floor("severe")
