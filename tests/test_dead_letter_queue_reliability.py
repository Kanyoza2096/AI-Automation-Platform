import json
from datetime import datetime, timedelta, timezone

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

    claimed = queue.pop_retryable(limit=1)

    assert len(claimed) == 1
    assert claimed[0]["payload"]["claim_token"]
    assert claimed[0]["payload"]["claim_expires_at"]
    # A second consumer cannot take the same live lease.
    assert queue.pop_retryable(limit=1) == []

    assert queue.defer(claimed[0], "provider cooldown active", delay_seconds=3600)
    persisted = _read_entries(path)[0]["payload"]
    assert "claim_token" not in persisted
    assert "claim_expires_at" not in persisted
    assert persisted["retry_count"] == 0
    assert persisted["last_defer_reason"] == "provider cooldown active"
    assert queue.pop_retryable(limit=1) == []


def test_dlq_retry_attempts_use_bounded_backoff_and_preserve_exhausted_evidence(tmp_path):
    path = tmp_path / "dlq.json"
    path.write_text(json.dumps([_ready_entry()]), encoding="utf-8")
    queue = DeadLetterQueue(file_path=str(path))

    for attempt in range(1, DeadLetterQueue.MAX_RETRY_ATTEMPTS + 1):
        claimed = queue.pop_retryable(limit=1)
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
    assert queue.pop_retryable(limit=1) == []
    # Exhaustion is durable evidence, not destructive deletion.
    assert queue.get_count() == 1


def test_dlq_resolve_keeps_a_non_retryable_audit_record(tmp_path):
    path = tmp_path / "dlq.json"
    path.write_text(json.dumps([_ready_entry()]), encoding="utf-8")
    queue = DeadLetterQueue(file_path=str(path))

    claimed = queue.pop_retryable(limit=1)[0]
    assert queue.resolve(claimed, "job scope mismatch")

    persisted = _read_entries(path)[0]
    assert persisted["payload"]["retry_exhausted"] is True
    assert persisted["payload"]["terminal_reason"] == "job scope mismatch"
    assert queue.pop_retryable(limit=1) == []

