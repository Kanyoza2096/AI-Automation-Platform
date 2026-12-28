from pathlib import Path


def test_scheduled_post_finalizer_accepts_director_pending_and_enforces_tenant_scope():
    source = Path("core/publish_outbox.py").read_text()
    start = source.index("    def _finalize_scheduled_post(")
    end = source.index("    # ── Item processing", start)
    method = " ".join(source[start:end].split())
    assert '.eq( "id", scheduled_post_id )' in method
    assert '.eq( "workspace_id", item.workspace_id )' in method
    assert '.eq( "brand_id", item.brand_id )' in method
    assert '"director_pending"' in method
    assert '.select("id,status,outbox_id").execute()' in method
    assert 'and str(row.get("outbox_id")) == str(item.id)' in method
    assert 'update = {"status": status, "outbox_id": item.id}' in method
    assert 'f"outbox_id.is.null,outbox_id.eq.{item.id}"' in method
    assert '"reconciliation_required"' in method


from types import SimpleNamespace

from core.publish_outbox import OutboxItem, PublishOutbox


class _FinalizerQuery:
    def __init__(self, row):
        self.row = row
        self.filters = {}
        self.allowed_statuses = None
        self.update_values = {}

    def update(self, values):
        self.update_values = values
        return self

    def eq(self, key, value):
        self.filters[key] = value
        return self

    def in_(self, key, values):
        assert key == "status"
        self.allowed_statuses = values
        return self

    def or_(self, expression):
        self.outbox_link_filter = expression
        return self

    def select(self, *_args, **_kwargs):
        return self

    def execute(self):
        matches = all(self.row.get(key) == value for key, value in self.filters.items())
        matches = matches and self.row.get("status") in (self.allowed_statuses or [])
        if hasattr(self, "outbox_link_filter"):
            allowed_outbox_id = self.outbox_link_filter.split("outbox_id.eq.", 1)[1]
            matches = matches and self.row.get("outbox_id") in (None, allowed_outbox_id)
        if not matches:
            return SimpleNamespace(data=[])
        self.row.update(self.update_values)
        return SimpleNamespace(data=[{
            "id": self.row["id"],
            "status": self.row["status"],
            "outbox_id": self.row.get("outbox_id"),
        }])


class _FinalizerDB:
    def __init__(self, row):
        self.query = _FinalizerQuery(row)

    def table(self, _name):
        return self.query


def _finalizer_item():
    return OutboxItem(
        id="outbox-a",
        workspace_id="workspace-a",
        decision_id="decision-a",
        correlation_id="correlation-a",
        brand_id="brand-a",
        platform="facebook",
        caption="caption",
        topic="topic",
        payload={"scheduled_post_id": "scheduled-row-a"},
    )


def test_scheduled_post_finalizer_confirms_exact_tenant_row():
    row = {
        "id": "scheduled-row-a",
        "workspace_id": "workspace-a",
        "brand_id": "brand-a",
        "status": "director_pending",
    }
    outbox = PublishOutbox()
    outbox._db = _FinalizerDB(row)
    item = _finalizer_item()

    assert outbox._finalize_scheduled_post(item, "published") is True
    assert row["status"] == "published"
    assert row["outbox_id"] == item.id
    assert item.payload["scheduled_post_finalization"]["status"] == "confirmed"


def test_scheduled_post_finalizer_records_reconciliation_on_scope_mismatch():
    row = {
        "id": "scheduled-row-a",
        "workspace_id": "workspace-other",
        "brand_id": "brand-a",
        "status": "director_pending",
    }
    outbox = PublishOutbox()
    outbox._db = _FinalizerDB(row)
    item = _finalizer_item()

    assert outbox._finalize_scheduled_post(item, "published") is False
    assert row["status"] == "director_pending"
    assert item.payload["scheduled_post_finalization"]["status"] == "reconciliation_required"


def test_scheduled_post_finalizer_does_not_overwrite_a_different_outbox_link():
    row = {
        "id": "scheduled-row-a",
        "workspace_id": "workspace-a",
        "brand_id": "brand-a",
        "status": "director_pending",
        "outbox_id": "another-outbox",
    }
    outbox = PublishOutbox()
    outbox._db = _FinalizerDB(row)
    item = _finalizer_item()

    assert outbox._finalize_scheduled_post(item, "published") is False
    assert row["outbox_id"] == "another-outbox"
    assert row["status"] == "director_pending"
    assert item.payload["scheduled_post_finalization"]["status"] == "reconciliation_required"
