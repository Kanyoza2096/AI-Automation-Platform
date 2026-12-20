import json
from datetime import datetime, timedelta, timezone

from types import SimpleNamespace

from scheduler.brand_scheduler import DeadLetterQueue


def _ready_entry(entry_id="dlq-1"):
    return {
        "id": entry_id,
        "kind": "publish_failure",
        "workspace_id": "workspace-a",
        "error": "temporary workflow failure",
        "payload": {
            "brand_id": "brand-a",
            "source": "scheduled",
            "retry_count": 0,
            "next_retry_at": (
                datetime.now(timezone.utc) - timedelta(seconds=5)
            ).isoformat(),
        },
    }


def _read_entries(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_dlq_claim_is_leased_until_released(tmp_path):
    path = tmp_path / "dlq.json"
    path.write_text(json.dumps([_ready_entry()]), encoding="utf-8")
    queue = DeadLetterQueue(file_path=str(path))

    claimed = queue.pop_retryable(limit=1, brand_id="brand-a", workspace_id="workspace-a")

    assert len(claimed) == 1
    assert claimed[0]["payload"]["claim_token"]
    assert claimed[0]["payload"]["claim_expires_at"]
    # A second consumer cannot take the same live lease.
    assert queue.pop_retryable(limit=1, brand_id="brand-a", workspace_id="workspace-a") == []

    assert queue.defer(claimed[0], "provider cooldown active", delay_seconds=3600)
    persisted = _read_entries(path)[0]["payload"]
    assert "claim_token" not in persisted
    assert "claim_expires_at" not in persisted
    assert persisted["retry_count"] == 0
    assert persisted["last_defer_reason"] == "provider cooldown active"
    assert queue.pop_retryable(limit=1, brand_id="brand-a", workspace_id="workspace-a") == []


def test_dlq_retry_attempts_use_bounded_backoff_and_preserve_exhausted_evidence(tmp_path):
    path = tmp_path / "dlq.json"
    path.write_text(json.dumps([_ready_entry()]), encoding="utf-8")
    queue = DeadLetterQueue(file_path=str(path))

    for attempt in range(1, DeadLetterQueue.MAX_RETRY_ATTEMPTS + 1):
        claimed = queue.pop_retryable(limit=1, brand_id="brand-a", workspace_id="workspace-a")
        assert len(claimed) == 1
        assert queue.reschedule(
            claimed[0], f"retry failure {attempt}", delay_seconds=1
        )
        stored = _read_entries(path)[0]
        payload = stored["payload"]
        assert payload["retry_count"] == attempt
        assert "claim_token" not in payload
        if attempt < DeadLetterQueue.MAX_RETRY_ATTEMPTS:
            # Move only the test fixture's due time into the past.
            payload["next_retry_at"] = (
                datetime.now(timezone.utc) - timedelta(seconds=5)
            ).isoformat()
            path.write_text(json.dumps([stored]), encoding="utf-8")

    terminal = _read_entries(path)[0]
    assert terminal["payload"]["retry_exhausted"] is True
    assert terminal["payload"]["terminal_reason"] == "dead_letter_retry_limit_reached"
    assert terminal["error"] == "retry failure 5"
    assert queue.pop_retryable(limit=1, brand_id="brand-a", workspace_id="workspace-a") == []
    # Exhaustion is durable evidence, not destructive deletion.
    assert queue.get_count() == 1


def test_dlq_resolve_keeps_a_non_retryable_audit_record(tmp_path):
    path = tmp_path / "dlq.json"
    path.write_text(json.dumps([_ready_entry()]), encoding="utf-8")
    queue = DeadLetterQueue(file_path=str(path))

    claimed = queue.pop_retryable(limit=1, brand_id="brand-a", workspace_id="workspace-a")[0]
    assert queue.resolve(claimed, "job scope mismatch")

    persisted = _read_entries(path)[0]
    assert persisted["payload"]["retry_exhausted"] is True
    assert persisted["payload"]["terminal_reason"] == "job scope mismatch"
    assert queue.pop_retryable(limit=1, brand_id="brand-a", workspace_id="workspace-a") == []

def test_scheduled_dlq_with_job_id_uses_slot_reconciliation_not_manual_job_lookup():
    from datetime import date
    from types import SimpleNamespace

    from scheduler.brand_scheduler import BrandScheduler, DeadLetterQueue

    entry = {
        "id": 55,
        "kind": "publish_failure",
        "payload": {
            "source": "scheduled",
            "automation_job_id": "pub_20261205_archived",
            "today": "2026-12-05",
            "hour": 16,
            "retry_count": 0,
        },
    }

    class Queue:
        _extract_meta = staticmethod(DeadLetterQueue._extract_meta)

        def __init__(self):
            self.acked = []
            self.deferred = []

        def pop_retryable(self, limit=3, *, brand_id, workspace_id):
            assert limit == 3
            assert brand_id == "brand-a"
            assert workspace_id == "workspace-a"
            return [entry]

        def ack(self, value):
            self.acked.append(value)
            return True

        def defer(self, *args, **kwargs):
            self.deferred.append((args, kwargs))
            return True

        def reschedule(self, *args, **kwargs):
            self.deferred.append((args, kwargs))
            return True

        def resolve(self, *args, **kwargs):
            self.deferred.append((args, kwargs))
            return True

    class JobService:
        def find_by_id(self, _job_id):
            raise AssertionError(
                "scheduled entries must use slot idempotency, not manual job lookup"
            )

        def has_recent_provider_outage(self, **_kwargs):
            return False

    scheduler = BrandScheduler.__new__(BrandScheduler)
    scheduler.brand = SimpleNamespace(
        id="brand-a", name="Brand A", workspace_id="workspace-a"
    )
    scheduler._job_service = JobService()
    scheduler._dead_letter_queue = Queue()
    scheduler._metrics = SimpleNamespace(retry_attempts_total=0)
    scheduler._get_or_create_automation_job = lambda **_kwargs: (
        None, "SLOT_TERMINAL"
    )

    scheduler._retry_dead_letter_queue()

    assert scheduler._metrics.retry_attempts_total == 1
    assert scheduler._dead_letter_queue.acked == [entry]
    assert scheduler._dead_letter_queue.deferred == []


def test_supabase_dlq_scan_pages_past_old_delayed_entries():
    from copy import deepcopy

    now = datetime.now(timezone.utc)
    rows = []
    for index in range(1, 502):
        due = index == 501
        rows.append({
            "id": index,
            "kind": "publish_failure",
            "workspace_id": "workspace-a",
            "error": "delayed failure",
            "payload": {
                "brand_id": "brand-a",
                "retry_count": 0,
                "next_retry_at": (
                    now - timedelta(seconds=1)
                    if due else now + timedelta(days=1)
                ).isoformat(),
            },
        })

    class Query:
        def __init__(self, client):
            self.client = client
            self.filters = {}
            self.cursor = None
            self.limit_value = 1000
            self.updates = None
            self.null_filters = []

        def select(self, *_args, **_kwargs):
            return self

        def eq(self, key, value):
            self.filters[key] = value
            return self

        def gt(self, key, value):
            if key == "id":
                self.cursor = value
            return self

        def order(self, *_args, **_kwargs):
            return self

        def limit(self, value):
            self.limit_value = value
            return self

        def update(self, values):
            self.updates = values
            return self

        def is_(self, key, value):
            self.null_filters.append((key, value))
            return self

        def execute(self):
            candidates = self.client.rows
            if self.updates is not None:
                entry_id = self.filters.get("id")
                candidates = [row for row in candidates if row["id"] == entry_id]
                old_token = self.filters.get("payload->>claim_token")
                if old_token is not None:
                    candidates = [
                        row for row in candidates
                        if row["payload"].get("claim_token") == old_token
                    ]
                elif self.null_filters:
                    candidates = [
                        row for row in candidates
                        if not row["payload"].get("claim_token")
                    ]
                if candidates:
                    candidates[0]["payload"] = self.updates["payload"]
                return SimpleNamespace(data=deepcopy(candidates))

            if self.filters.get("kind"):
                candidates = [
                    row for row in candidates
                    if row["kind"] == self.filters["kind"]
                ]
            if self.filters.get("workspace_id"):
                candidates = [
                    row for row in candidates
                    if row["workspace_id"] == self.filters["workspace_id"]
                ]
            if self.filters.get("payload->>brand_id"):
                candidates = [
                    row for row in candidates
                    if row["payload"].get("brand_id")
                    == self.filters["payload->>brand_id"]
                ]
            if self.cursor is not None:
                candidates = [row for row in candidates if row["id"] > self.cursor]
            candidates = sorted(candidates, key=lambda row: row["id"])
            return SimpleNamespace(data=deepcopy(candidates[: self.limit_value]))

    class Client:
        def __init__(self, records):
            self.rows = records

        def table(self, _name):
            return Query(self)

    queue = DeadLetterQueue(supabase_client=Client(rows))
    claimed = queue.pop_retryable(
        limit=1, brand_id="brand-a", workspace_id="workspace-a"
    )

    assert len(claimed) == 1
    assert claimed[0]["id"] == 501
    assert claimed[0]["payload"]["claim_token"]


def test_file_dlq_claims_are_isolated_to_brand_and_workspace(tmp_path):
    path = tmp_path / "dlq.json"
    own = _ready_entry("own-brand")
    foreign = _ready_entry("foreign-brand")
    foreign["payload"]["brand_id"] = "brand-b"
    foreign["workspace_id"] = "workspace-b"
    path.write_text(json.dumps([foreign, own]), encoding="utf-8")

    queue = DeadLetterQueue(file_path=str(path))
    claimed = queue.pop_retryable(
        limit=10, brand_id="brand-a", workspace_id="workspace-a"
    )

    assert [entry["id"] for entry in claimed] == ["own-brand"]
    stored = _read_entries(path)
    assert "claim_token" not in stored[0]["payload"]
    assert stored[1]["payload"]["claim_token"]


def test_dlq_refuses_unscoped_retrieval(tmp_path):
    path = tmp_path / "dlq.json"
    path.write_text(json.dumps([_ready_entry()]), encoding="utf-8")
    queue = DeadLetterQueue(file_path=str(path))

    assert queue.pop_retryable(limit=1) == []
    assert "claim_token" not in _read_entries(path)[0]["payload"]


def test_manual_dlq_job_missing_from_live_table_is_reconciled_against_tenant_archive(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED", "false")

    from scheduler.brand_scheduler import BrandScheduler, DeadLetterQueue

    entry = {
        "id": 54,
        "kind": "publish_failure",
        "workspace_id": "workspace-a",
        "payload": {
            "brand_id": "brand-a",
            "source": "manual",
            "automation_job_id": "pub_20261205_manual_archived",
            "retry_count": 0,
        },
    }

    class Queue:
        _extract_meta = staticmethod(DeadLetterQueue._extract_meta)

        def __init__(self):
            self.acked = []
            self.rescheduled = []
            self.resolved = []

        def pop_retryable(self, limit=3, *, brand_id, workspace_id):
            assert limit == 3
            assert brand_id == "brand-a"
            assert workspace_id == "workspace-a"
            return [entry]

        def ack(self, value):
            self.acked.append(value)
            return True

        def reschedule(self, *args, **kwargs):
            self.rescheduled.append((args, kwargs))
            return True

        def resolve(self, *args, **kwargs):
            self.resolved.append((args, kwargs))
            return True

    class JobService:
        def find_by_id(self, _job_id):
            return None

        async def find_archived_by_job_id(
            self, job_id, *, brand_id, workspace_id
        ):
            assert job_id == "pub_20261205_manual_archived"
            assert brand_id == "brand-a"
            assert workspace_id == "workspace-a"
            return {"job_id": job_id}

    scheduler = BrandScheduler.__new__(BrandScheduler)
    scheduler.brand = SimpleNamespace(
        id="brand-a", name="Brand A", workspace_id="workspace-a"
    )
    scheduler._job_service = JobService()
    scheduler._dead_letter_queue = Queue()
    scheduler._metrics = SimpleNamespace(retry_attempts_total=0)

    scheduler._retry_dead_letter_queue()

    assert scheduler._dead_letter_queue.acked == [entry]
    assert scheduler._dead_letter_queue.rescheduled == []
    assert scheduler._dead_letter_queue.resolved == []


def test_manual_dlq_job_is_resolved_without_legacy_retry_when_routing_is_enabled(monkeypatch):
    from types import SimpleNamespace

    from scheduler.brand_scheduler import BrandScheduler, DeadLetterQueue

    monkeypatch.delenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED", raising=False)
    entry = {
        "id": 55,
        "kind": "publish_failure",
        "workspace_id": "workspace-a",
        "payload": {
            "brand_id": "brand-a",
            "source": "manual",
            "automation_job_id": "pub_20261205_manual_archived",
            "retry_count": 0,
        },
    }

    class Queue:
        _extract_meta = staticmethod(DeadLetterQueue._extract_meta)

        def __init__(self):
            self.acked = []
            self.rescheduled = []
            self.resolved = []

        def pop_retryable(self, limit=3, *, brand_id, workspace_id):
            assert limit == 3
            assert brand_id == "brand-a"
            assert workspace_id == "workspace-a"
            return [entry]

        def ack(self, value):
            self.acked.append(value)
            return True

        def reschedule(self, *args, **kwargs):
            self.rescheduled.append((args, kwargs))
            return True

        def resolve(self, *args, **kwargs):
            self.resolved.append((args, kwargs))
            return True

    class JobService:
        def find_by_id(self, _job_id):
            raise AssertionError("manual DLQ entries must not be replayed")

        async def find_archived_by_job_id(self, *_args, **_kwargs):
            raise AssertionError("manual DLQ entries must not be reconciled for replay")

    scheduler = BrandScheduler.__new__(BrandScheduler)
    scheduler.brand = SimpleNamespace(
        id="brand-a", name="Brand A", workspace_id="workspace-a"
    )
    scheduler._job_service = JobService()
    scheduler._dead_letter_queue = Queue()
    scheduler._metrics = SimpleNamespace(retry_attempts_total=0)

    scheduler._retry_dead_letter_queue()

    assert scheduler._dead_letter_queue.acked == []
    assert scheduler._dead_letter_queue.rescheduled == []
    assert len(scheduler._dead_letter_queue.resolved) == 1
    assert scheduler._dead_letter_queue.resolved[0][0][0] == entry
