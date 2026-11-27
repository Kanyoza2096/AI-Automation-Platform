from datetime import datetime, timezone

import pytest

from services.director.proposals import EngagementByHourDetector


class FakeQuery:
    def __init__(self, table, rows, calls):
        self.table = table
        self.rows = rows
        self.calls = calls
        self.filters = []
        self.order_by = None

    def select(self, fields):
        self.calls.append((self.table, "select", fields))
        return self

    def eq(self, field, value):
        self.filters.append(("eq", field, value))
        return self

    def gte(self, field, value):
        self.filters.append(("gte", field, value))
        return self

    def order(self, field, desc=False):
        self.order_by = (field, desc)
        return self

    def execute(self):
        rows = list(self.rows)
        for kind, field, value in self.filters:
            if kind == "eq":
                rows = [row for row in rows if row.get(field) == value]
            else:
                rows = [row for row in rows if str(row.get(field) or "") >= str(value)]
        if self.order_by:
            field, desc = self.order_by
            rows.sort(key=lambda row: row.get(field) or "", reverse=desc)
        self.calls.append((self.table, "execute", tuple(self.filters)))
        return type("Response", (), {"data": rows})()


class FakeSupabase:
    def __init__(self, tables):
        self.tables = tables
        self.calls = []

    def table(self, name):
        return FakeQuery(name, self.tables.get(name, []), self.calls)


def _fixture():
    brand = {"id": "brand-a", "name": "Test brand", "posting_schedule": {"content_hours": [8]}}
    history = []
    metrics = []
    hours = (9, 10, 11)
    for hour in hours:
        for n in range(10):
            post_id = f"post-{hour}-{n}"
            published = f"2026-11-26T{hour:02d}:00:00+00:00"
            history.append({"id": post_id, "facebook_post_id": f"fb-{post_id}", "published_at": published, "workspace_id": "ws-a", "brand_id": "brand-a"})
            values = {9: (5, 1, 0), 10: (10, 2, 1), 11: (1, 0, 0)}[hour]
            metrics.append({
                "post_id": post_id,
                "facebook_post_id": f"fb-{post_id}",
                "likes": values[0], "comments": values[1], "shares": values[2],
                "post_created_at": published,
                "fetched_at": "2026-11-27T06:00:00+00:00",
                "workspace_id": "ws-a", "brand_id": "brand-a",
            })
    return brand, history, metrics


@pytest.mark.asyncio
async def test_engagement_detector_reads_metrics_from_post_engagement_and_scopes_workspace():
    brand, history, metrics = _fixture()
    supabase = FakeSupabase({
        "brands": [{"id": brand["id"], "name": brand["name"], "posting_schedule": brand["posting_schedule"], "workspace_id": "ws-a", "status": "active"}],
        "post_history": history,
        "post_engagement": metrics,
    })
    detector = EngagementByHourDetector()
    signals = await detector.detect(
        "ws-a",
        {
            "supabase_client": supabase,
            "since": datetime(2026, 11, 20, tzinfo=timezone.utc),
        },
    )
    assert len(signals) == 1
    assert signals[0].payload["suggested_peak_hours"] == [10]
    assert signals[0].payload["sample_size"] == 10
    assert signals[0].payload["lift_pct"] >= 20
    assert any(
        table == "post_engagement" and "workspace_id" in [f[1] for f in filters if f[0] == "eq"]
        for table, _, filters in supabase.calls if _ == "execute"
    )


@pytest.mark.asyncio
async def test_engagement_detector_skips_when_metrics_are_missing():
    brand, history, _ = _fixture()
    supabase = FakeSupabase({
        "brands": [{"id": brand["id"], "name": brand["name"], "posting_schedule": brand["posting_schedule"], "workspace_id": "ws-a", "status": "active"}],
        "post_history": history,
        "post_engagement": [],
    })
    signals = await EngagementByHourDetector().detect(
        "ws-a",
        {"supabase_client": supabase, "since": datetime(2026, 11, 20, tzinfo=timezone.utc)},
    )
    assert signals == []
