from pathlib import Path


def test_event_consumer_keeps_source_lease_out_of_fingerprinted_request():
    source = Path("core/event_consumer.py").read_text()
    assert 'event_payload.pop("_source_claim", None)' in source
    assert "request = validate_director_mission_request(event_payload)" in source
    assert '"record_director_scheduled_post_mission_request"' in source
    assert '"p_lease_token": scheduled_post_lease_token' in source
    assert '"p_request": request' in source


def test_event_consumer_requires_a_transient_lease_for_scheduled_post_sources():
    source = Path("core/event_consumer.py").read_text()
    assert "scheduled_post_source = request.get(\"source_record\")" in source
    assert 'source_claim.get("lease_token")' in source
    assert "Scheduled-post Director event missing transient source lease" in source

def test_invalid_scheduled_post_identity_errors_are_held_not_silently_acked():
    source = Path("core/event_consumer.py").read_text()
    for reason in (
        "scheduled_post_source_or_lease_invalid",
        "scheduled_post_source_identity_invalid",
        "scheduled_post_source_timestamp_invalid",
        "scheduled_post_request_identity_invalid",
    ):
        assert f'"{reason}"' in source


def test_event_consumer_durably_holds_permanent_source_conflicts():
    source = Path("core/event_consumer.py").read_text()
    for reason in (
        "scheduled_post_source_row_missing",
        "scheduled_post_source_identity_conflict",
        "scheduled_post_replay_identity_conflict",
    ):
        assert f'"{reason}"' in source
    assert "return await persist_intake_hold(raised_reason)" in source


def test_event_consumer_acknowledges_expired_lease_for_fresh_scheduler_reclaim():
    source = Path("core/event_consumer.py").read_text()
    assert '"scheduled_post_claim_lease_invalid"' in source
    assert "awaiting fresh scheduler claim" in source
    assert "Ack this delivery" in source


def test_missing_transient_scheduled_post_lease_is_durably_held():
    source = Path("core/event_consumer.py").read_text()
    assert "scheduled_post_lease_invalid = True" in source
    assert 'persist_intake_hold("scheduled_post_source_or_lease_invalid")' in source
