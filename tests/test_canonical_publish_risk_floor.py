"""Canonical publishing cannot be downgraded below its Action Kernel risk floor."""
import pytest

from domain.publishing.canonical_pipeline import _effective_publish_risk_level


@pytest.mark.parametrize(
    ("declared", "expected"),
    [
        ("trivial", "high"),
        ("low", "high"),
        ("medium", "high"),
        ("high", "high"),
        ("critical", "critical"),
        ("unknown", "high"),
        (None, "high"),
    ],
)
def test_publish_risk_is_floored_by_the_registered_action_contract(declared, expected):
    assert _effective_publish_risk_level(declared) == expected

def test_low_declared_risk_still_requires_director_governance_for_publish():
    from domain.publishing.canonical_pipeline import _governance_required_for

    effective_risk = _effective_publish_risk_level("low")
    assert effective_risk == "high"
    assert _governance_required_for(effective_risk, False) is True
