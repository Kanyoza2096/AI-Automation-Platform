from core.event_consumer import EventConsumer


def _base_payload(**overrides):
    payload = {
        "trigger": "automation_job_stale_backlog",
        "failed_jobs": 0,
        "stale_jobs": 1,
        "retry_pending_jobs": 1,
        "oldest_active_minutes": 1440,
        "correlation_id": "job-recovery-test",
        "recovery_mode": "bounded_advisory_sweep",
        "automatic_retry": False,
        "publication_replay_allowed": False,
    }
    payload.update(overrides)
    return payload


def test_event_consumer_accepts_aged_stale_backlog_request():
    assert EventConsumer._is_valid_director_job_recovery_request(_base_payload())


def test_event_consumer_rejects_stale_backlog_below_age_threshold():
    payload = _base_payload(oldest_active_minutes=359)
    assert not EventConsumer._is_valid_director_job_recovery_request(payload)


def test_event_consumer_rejects_stale_backlog_without_stuck_jobs():
    payload = _base_payload(stale_jobs=0, retry_pending_jobs=0)
    assert not EventConsumer._is_valid_director_job_recovery_request(payload)


def test_event_consumer_preserves_failure_threshold_contract():
    payload = _base_payload(
        trigger="automation_job_failure_threshold",
        failed_jobs=9,
        stale_jobs=0,
        retry_pending_jobs=0,
        oldest_active_minutes=0,
    )
    assert EventConsumer._is_valid_director_job_recovery_request(payload)


def test_event_consumer_rejects_failure_threshold_below_nine():
    payload = _base_payload(
        trigger="automation_job_failure_threshold",
        failed_jobs=8,
        stale_jobs=0,
        retry_pending_jobs=0,
        oldest_active_minutes=0,
    )
    assert not EventConsumer._is_valid_director_job_recovery_request(payload)


def test_event_consumer_rejects_unsafe_automatic_retry_or_replay():
    assert not EventConsumer._is_valid_director_job_recovery_request(
        _base_payload(automatic_retry=True)
    )
    assert not EventConsumer._is_valid_director_job_recovery_request(
        _base_payload(publication_replay_allowed=True)
    )


def test_event_consumer_rejects_malformed_counts_and_identity():
    assert not EventConsumer._is_valid_director_job_recovery_request(
        _base_payload(stale_jobs=True)
    )
    assert not EventConsumer._is_valid_director_job_recovery_request(
        _base_payload(correlation_id=" ")
    )
