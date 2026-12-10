from __future__ import annotations

from types import SimpleNamespace

import pytest

from services.business_onboarding import BusinessOnboardingKernel


def test_business_onboarding_resumes_after_partial_provisioning_without_duplicates(monkeypatch):
    class Query:
        def __init__(self, db, table):
            self.db, self.table = db, table
            self.filters, self.contains_filters, self.payload, self.operation = [], [], None, "select"
            self.single = False

        def select(self, *args, **kwargs):
            self.operation = "select"
            return self

        def eq(self, key, value):
            self.filters.append((key, value))
            return self

        def contains(self, key, value):
            self.contains_filters.append((key, dict(value)))
            return self

        def limit(self, value):
            self.limit_value = value
            return self

        def maybe_single(self):
            self.single = True
            return self

        def insert(self, row):
            self.operation, self.payload = "insert", dict(row)
            return self

        def update(self, row):
            self.operation, self.payload = "update", dict(row)
            return self

        def execute(self):
            rows = self.db.rows.setdefault(self.table, [])
            matches = [row for row in rows if all(row.get(k) == v for k, v in self.filters)
                       and all(all(row.get(k, {}).get(inner) == value for inner, value in expected.items())
                               for k, expected in self.contains_filters)]
            if getattr(self, "limit_value", None):
                matches = matches[:self.limit_value]
            if self.operation == "select":
                data = (dict(matches[0]) if matches else None) if self.single else matches
                return SimpleNamespace(data=data)
            if self.operation == "insert":
                if self.db.fail_table == self.table:
                    self.db.fail_table = None
                    raise RuntimeError("injected_interruption")
                unique = {
                    "business_onboarding_plans": ("plan_id",),
                    "brands": ("id",),
                    "agent_identities": ("workspace_id", "agent_id"),
                    "business_automation_rules": ("rule_id",),
                }.get(self.table, ())
                if unique and any(all(row.get(k) == self.payload.get(k) for k in unique) for row in rows):
                    raise ValueError("duplicate_resource")
                rows.append(dict(self.payload))
                return SimpleNamespace(data=dict(self.payload))
            if self.operation == "update":
                for row in matches:
                    row.update(self.payload)
                return SimpleNamespace(data=matches)
            raise AssertionError(self.operation)

    class DB:
        def __init__(self):
            self.rows = {}
            self.fail_table = "business_automation_rules"

        def table(self, name):
            return Query(self, name)

    monkeypatch.delenv("KDO_AGENT_REGISTRY_DATABASE_URL", raising=False)
    db = DB()
    plan = {
        "plan_id": "plan-resume-1",
        "business_profile": {"business_type": "coffee_shop", "audience": "local customers"},
        "content_pillars": ["coffee"],
        "workers": [{"role": "content_writer", "purpose": "write posts", "capabilities": ["content.write"]}],
        "rules": [{"id": "daily-post", "name": "Daily post", "trigger": "schedule",
                   "action": "draft_content", "risk": "low"}],
        "connectors": [],
    }
    kernel = BusinessOnboardingKernel(db)
    with pytest.raises(RuntimeError, match="injected_interruption"):
        kernel.provision("ws-resume", plan)

    plan_row = db.rows["business_onboarding_plans"][0]
    assert plan_row["status"] == "failed"
    assert plan_row["provisioned"]["brand"].startswith("onboard_")
    assert len(db.rows["brands"]) == 1
    assert len(db.rows["agent_identities"]) == 1
    assert "business_automation_rules" not in db.rows
    legacy_brand_id = "onboard_legacy123456"
    db.rows["brands"][0]["id"] = legacy_brand_id
    db.rows["brands"][0]["slug"] = "coffee-shop-" + legacy_brand_id[-6:]
    # Simulate a legacy partial plan whose old checkpoint never recorded the
    # random brand ID even though the brand insert itself succeeded.
    plan_row["provisioned"]["brand"] = None

    # A restart with a newly configured registry DSN must not migrate this
    # in-flight legacy saga to a different persistence system.
    monkeypatch.setenv("KDO_AGENT_REGISTRY_DATABASE_URL", "postgresql://unused")
    result = kernel.provision("ws-resume", plan)
    assert result["status"] == "ready"
    assert len(db.rows["brands"]) == 1
    assert db.rows["brands"][0]["id"] == legacy_brand_id
    assert len(db.rows["agent_identities"]) == 1
    assert len(db.rows["business_automation_rules"]) == 1
    assert db.rows["business_automation_rules"][0]["enabled"] is False
    assert db.rows["business_onboarding_plans"][0]["status"] == "ready"
    assert "recovery" not in db.rows["business_onboarding_plans"][0]["provisioned"]
