from datetime import datetime, timezone

from models.automation_job import AutomationJob


def test_scheduled_post_job_identity_is_stable_per_workspace_brand_and_row():
    first = AutomationJob.for_scheduled_post(
        brand_id="brand-a",
        workspace_id="workspace-a",
        source_record_id="row-42",
        slot_date="2026-12-27",
        slot_hour=18,
        timezone_name="Africa/Blantyre",
        job_id="pub_scheduled_post_42",
        platform="facebook",
    )
    retry = AutomationJob.for_scheduled_post(
        brand_id="brand-a",
        workspace_id="workspace-a",
        source_record_id="row-42",
        slot_date="2026-12-27",
        slot_hour=18,
        timezone_name="Africa/Blantyre",
        job_id="pub_scheduled_post_42",
        platform="facebook",
    )
    other_row = AutomationJob.for_scheduled_post(
        brand_id="brand-a",
        workspace_id="workspace-a",
        source_record_id="row-43",
        slot_date="2026-12-27",
        slot_hour=18,
        timezone_name="Africa/Blantyre",
        job_id="pub_scheduled_post_43",
        platform="facebook",
    )

    assert first.idempotency_key == retry.idempotency_key
    assert first.idempotency_key != other_row.idempotency_key
    assert first.source == "scheduled"
    assert first.scheduled_for == datetime(2026, 12, 27, 16, 0, tzinfo=timezone.utc)


def test_scheduled_post_job_identity_is_workspace_scoped():
    first = AutomationJob.for_scheduled_post(
        brand_id="brand-a",
        workspace_id="workspace-a",
        source_record_id="row-42",
        slot_date="2026-12-27",
        slot_hour=18,
        timezone_name="Africa/Blantyre",
        job_id="pub_scheduled_post_42",
    )
    other_workspace = AutomationJob.for_scheduled_post(
        brand_id="brand-a",
        workspace_id="workspace-b",
        source_record_id="row-42",
        slot_date="2026-12-27",
        slot_hour=18,
        timezone_name="Africa/Blantyre",
        job_id="pub_scheduled_post_42",
    )
    assert first.idempotency_key != other_workspace.idempotency_key
