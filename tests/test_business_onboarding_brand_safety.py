from __future__ import annotations

from types import SimpleNamespace

from services.business_onboarding import BusinessOnboardingKernel


class Query:
    def __init__(self, db, table):
        self.db, self.table_name = db, table
        self.filters = []
        self.contains_filters = []
        self.operation = "select"
        self.payload = None

    def select(self, *args, **kwargs):
        self.operation = "select"
        return self

    def eq(self, key, value):
        self.filters.append((key, value))
        return self

    def contains(self, key, value):
        self.contains_filters.append((key, value))
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def maybe_single(self):
        self.single = True
        return self

    def insert(self, payload):
        self.operation, self.payload = "insert", dict(payload)
        return self

    def update(self, payload):
        self.operation, self.payload = "update", dict(payload)
        return self

    def execute(self):
        rows = self.db.rows.setdefault(self.table_name, [])
        matches = [
            row for row in rows
            if all(row.get(key) == value for key, value in self.filters)
            and all(all(row.get(key, {}).get(inner) == value
                        for inner, value in expected.items())
                    for key, expected in self.contains_filters)
        ]
        if self.operation == "select":
            if getattr(self, "single", False):
                return SimpleNamespace(data=dict(matches[0]) if matches else None)
            return SimpleNamespace(data=matches[:getattr(self, "limit_value", len(matches))])
        if self.operation == "insert":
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

    def table(self, name):
        return Query(self, name)


def test_onboarding_brand_is_paused_until_explicit_activation(monkeypatch):
    monkeypatch.delenv("KDO_AGENT_REGISTRY_DATABASE_URL", raising=False)
    db = DB()
    plan = {
        "plan_id": "plan-paused-brand",
        "business_profile": {"business_type": "coffee_shop", "audience": "local customers"},
        "workers": [],
        "rules": [],
        "connectors": [],
        "content_pillars": ["coffee"],
    }

    result = BusinessOnboardingKernel(db).provision("ws-onboarding-test", plan)

    assert result["status"] == "ready"
    assert result["activation_allowed"] is False
    assert db.rows["brands"][0]["status"] == "paused"
    assert db.rows.get("business_automation_rules", []) == []
