from __future__ import annotations

import pytest

from services.business_onboarding import BusinessOnboardingKernel


def test_worker_onboarding_fails_closed_before_any_legacy_writes(monkeypatch):
    class DB:
        def __init__(self):
            self.calls = []

        def table(self, name):
            self.calls.append(name)
            raise AssertionError("database writes/reads must not start without registry DSN")

    monkeypatch.delenv("KDO_AGENT_REGISTRY_DATABASE_URL", raising=False)
    db = DB()
    kernel = BusinessOnboardingKernel(db)
    plan = {
        "plan_id": "plan-registry-required",
        "business_profile": {"business_type": "coffee_shop", "audience": "local customers"},
        "workers": [{"role": "content_writer", "purpose": "write posts",
                     "capabilities": ["content.write"]}],
        "rules": [],
        "connectors": [],
        "content_pillars": ["coffee"],
    }

    with pytest.raises(RuntimeError, match="onboarding_registry_store_required"):
        kernel.provision("ws-onboarding-test", plan)

    assert db.calls == []
