from datetime import date

import pytest

from services.director.scheduled_mission_requests import (
    build_scheduled_mission_request,
    validate_scheduled_mission_request,
)


def _request(**overrides):
    values = {
        "workspace_id": "workspace-a",
        "brand_id": "brand-a",
        "automation_job_id": "job_a",
        "job_id": "pub_20261209_abcdef12",
        "automation_job_idempotency_key": "brand-a-2026-12-09-7-content",
        "slot_date": date(2026, 12, 9),
        "slot_hour": 7,
        "timezone_name": "Africa/Blantyre",
        "platform": "facebook",
        "source": "scheduled",
    }
    values.update(overrides)
    return build_scheduled_mission_request(**values)


def test_scheduled_request_has_stable_tenant_scoped_identity():
    first = _request()
    second = _request()
    assert first == second
    assert first["workspace_id"] == "workspace-a"
    assert first["request_id"]
    assert first["correlation_id"]
    assert first["request_fingerprint"]
    assert first["governance"]["advisory_only"] is True
    assert first["governance"]["external_actions_authorized"] is False


@pytest.mark.parametrize("workspace_id", ["", "default", "unbound", "platform"])
def test_scheduled_request_rejects_missing_or_synthetic_workspace(workspace_id):
    with pytest.raises(ValueError, match="workspace"):
        _request(workspace_id=workspace_id)


@pytest.mark.parametrize("slot_hour", [-1, 24, True])
def test_scheduled_request_rejects_invalid_slot_hour(slot_hour):
    with pytest.raises(ValueError, match="slot_hour"):
        _request(slot_hour=slot_hour)


def test_scheduled_request_rejects_unsupported_trigger_source():
    with pytest.raises(ValueError, match="source"):
        _request(source="manual")


def test_scheduled_request_validator_detects_tampering():
    request = _request()
    request["brand_id"] = "different-brand"
    with pytest.raises(ValueError, match="mismatch"):
        validate_scheduled_mission_request(request)


def test_scheduled_request_validator_rejects_authority_escalation():
    request = _request()
    request["governance"]["external_actions_authorized"] = True
    with pytest.raises(ValueError, match="governance"):
        validate_scheduled_mission_request(request)


def test_retries_keep_the_same_request_id_for_the_same_automation_job_key():
    original = _request(source="scheduled")
    retry = _request(source="queued_retry")
    # Retry-path labels are normalised to the stable scheduled-slot contract.
    assert original["trigger_source"] == retry["trigger_source"] == "scheduled"
    assert original["request_id"] == retry["request_id"]
    assert original["idempotency_key"] == retry["idempotency_key"]
    assert original["request_fingerprint"] == retry["request_fingerprint"]



def test_validator_accepts_and_strips_trusted_bus_nerve_metadata():
    request = _request()
    event_payload = {
        **request,
        "_nerve": {
            "workspace_id": request["workspace_id"],
            "brand_id": request["brand_id"],
            "correlation_id": request["correlation_id"],
            "event_name": "director.scheduled_content_mission.requested",
        },
    }
    assert validate_scheduled_mission_request(event_payload) == request



def test_inbox_migration_keeps_tenant_and_idempotency_guards():
    from pathlib import Path

    migration = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "212_director_scheduled_mission_request_inbox.sql"
    ).read_text(encoding="utf-8")
    assert "v_fingerprint !~ '^[0-9a-f]{64}$'" in migration
    assert "b.id::text = v_brand AND b.workspace_id::text = v_workspace" in migration
    assert "j.workspace_id::text = v_workspace" in migration
    assert "j.brand_id::text = v_brand" in migration
    assert "ON CONFLICT DO NOTHING" in migration
    assert "record_director_scheduled_mission_request(JSONB)" in migration
    assert "TO service_role" in migration
    assert "ENABLE ROW LEVEL SECURITY" in migration



def test_inbox_migration_has_no_executable_sql_after_commit():
    from pathlib import Path

    migration = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "212_director_scheduled_mission_request_inbox.sql"
    ).read_text(encoding="utf-8")
    tail = migration.split("COMMIT;", 1)[1]
    assert not tail.strip()
    assert migration.count("COMMIT;") == 1



def test_manual_request_has_unique_identity_and_no_scheduled_job_or_slot():
    from uuid import uuid4
    from services.director.scheduled_mission_requests import (
        build_manual_mission_request,
        validate_director_mission_request,
    )

    first = build_manual_mission_request(
        workspace_id="workspace-a",
        brand_id="brand-a",
        platform="facebook",
        objective="Prepare a fresh evidence-grounded content proposal.",
        expected_outcome="A reviewable draft for governed publication.",
        request_nonce=str(uuid4()),
        publication_intent=True,
    )
    second = build_manual_mission_request(
        workspace_id="workspace-a",
        brand_id="brand-a",
        platform="facebook",
        objective="Prepare a fresh evidence-grounded content proposal.",
        expected_outcome="A reviewable draft; no publication.",
        request_nonce=str(uuid4()),
    )
    assert first["trigger_source"] == "manual"
    assert first["publication_intent"] is True
    assert first["request_id"] != second["request_id"]
    assert first["idempotency_key"] != second["idempotency_key"]
    assert "automation_job_id" not in first
    assert "job_id" not in first
    assert "automation_job_idempotency_key" not in first
    assert "scheduled_slot" not in first
    assert validate_director_mission_request(first) == first
    assert first["governance"]["external_actions_authorized"] is False


def test_manual_request_validator_rejects_tampering_and_scheduled_identity():
    from uuid import uuid4
    from services.director.scheduled_mission_requests import (
        build_manual_mission_request,
        validate_director_mission_request,
    )

    request = build_manual_mission_request(
        workspace_id="workspace-a",
        brand_id="brand-a",
        platform="facebook",
        objective="Prepare a content proposal.",
        expected_outcome="A reviewable draft.",
        request_nonce=str(uuid4()),
    )
    request["automation_job_id"] = "fake-job"
    with pytest.raises(ValueError, match="fingerprint|source"):
        validate_director_mission_request(request)


def test_manual_trigger_receipt_lookup_is_exact_read_only_and_service_role_only():
    from pathlib import Path

    migration = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "230_director_manual_mission_receipt_lookup.sql"
    ).read_text(encoding="utf-8")
    assert "get_director_manual_mission_request" in migration
    assert "r.workspace_id = p_workspace_id" in migration
    assert "r.request_id = p_request_id" in migration
    assert "r.brand_id = p_brand_id" in migration
    assert "r.idempotency_key = p_idempotency_key" in migration
    assert "r.request_fingerprint = p_request_fingerprint" in migration
    assert "r.trigger_source = 'manual'" in migration
    assert "GRANT EXECUTE" in migration and "TO service_role" in migration
    assert "UPDATE public.director_scheduled_mission_requests" not in migration


def test_publish_handoff_audit_event_is_allowed_without_granting_authority():
    from pathlib import Path

    migration = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "231_director_publish_handoff_audit_event.sql"
    ).read_text(encoding="utf-8")
    assert "director_publish_handoff_authority_granted" in migration
    assert "director_swarm_authority_granted" in migration
    assert "ALTER TABLE public.agent_workload_identity_audit" in migration
    assert "INSERT INTO" not in migration and "UPDATE public.agent_identities" not in migration


def test_manual_inbox_migration_is_separate_from_automation_job_binding():
    from pathlib import Path

    migration = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "227_director_manual_mission_intake.sql"
    ).read_text(encoding="utf-8")
    assert "record_director_manual_mission_request" in migration
    assert "automation_job_id DROP NOT NULL" in migration
    assert "p_request ? 'automation_job_id'" in migration
    assert "p_request ? 'scheduled_slot'" in migration
    assert "b.id::text = v_brand AND b.workspace_id::text = v_workspace" in migration
    assert "ON CONFLICT DO NOTHING" in migration
    assert "TO service_role" in migration


def test_archive_aware_inbox_migration_requires_exact_prior_scheduler_event():
    from pathlib import Path

    migration = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "20261216143500_preserve_scheduler_director_intake_after_job_archive.sql"
    ).read_text(encoding="utf-8")
    assert "a.archive_reason = 'abandoned_unstarted_created'" in migration
    assert "a.attempt_count = 0" in migration
    assert "a.archived_job->>'id' = v_automation_job_id" in migration
    assert "a.archived_job->>'workspace_id' = v_workspace" in migration
    assert "a.archived_job->>'brand_id' = v_brand" in migration
    assert "a.archived_job->>'attempt_count' = '0'" in migration
    assert "e.event_name = 'director.scheduled_content_mission.requested'" in migration
    assert "e.payload->>'request_fingerprint' = v_fingerprint" in migration
    assert "e.created_at <= a.archived_at" in migration
    assert "pg_timezone_names" in migration
    assert "scheduled_for')::timestamptz" in migration
    assert "a.archived_job->>'last_error' IS NULL" in migration
    assert "FOR UPDATE" in migration
    assert "GRANT EXECUTE" in migration and "TO service_role" in migration



def test_scheduled_post_source_record_identity_and_caption_survive_director_envelope():
    request = _request(
        scheduled_post_id="scheduled-row-42",
        scheduled_post_caption="  Draft a post about the approved campaign topic.  ",
        scheduled_post_scheduled_for="2026-12-27T18:30:00+02:00",
    )
    assert request["source_record"] == {
        "type": "scheduled_post",
        "id": "scheduled-row-42",
        "caption": "  Draft a post about the approved campaign topic.  ",
        "scheduled_for": "2026-12-27T16:30:00+00:00",
    }
    assert validate_scheduled_mission_request(request)["source_record"] == request["source_record"]


def test_scheduled_post_source_record_is_fingerprint_protected():
    request = _request(
        scheduled_post_id="scheduled-row-42",
        scheduled_post_caption="Original caption",
        scheduled_post_scheduled_for="2026-12-27T16:30:00+00:00",
    )
    request["source_record"]["caption"] = "Tampered caption"
    with pytest.raises(ValueError, match="fingerprint"):
        validate_scheduled_mission_request(request)


@pytest.mark.parametrize(
    "overrides, error",
    [
        ({"scheduled_post_id": "row-1"}, "source_record_caption"),
        ({"scheduled_post_caption": "caption"}, "source_record_id"),
        ({"scheduled_post_id": "row-1", "scheduled_post_caption": "caption"}, "source_record_scheduled_for"),
        (
            {
                "scheduled_post_id": "row-1",
                "scheduled_post_caption": "caption",
                "scheduled_post_scheduled_for": "2026-12-27T16:30:00",
            },
            "timezone_required",
        ),
    ],
)
def test_scheduled_post_source_record_requires_complete_canonical_identity(overrides, error):
    with pytest.raises(ValueError, match=error):
        _request(**overrides)
