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
