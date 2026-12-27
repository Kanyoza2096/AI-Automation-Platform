from pathlib import Path


def test_scheduled_posts_queue_uses_scoped_director_claim_and_shared_event():
    source = Path("scheduler/brand_scheduler.py").read_text()
    method = source.split("    def _check_scheduled_posts(self) -> None:", 1)[1].split(
        "    def _get_or_create_automation_job(", 1
    )[0]
    assert "KDO_DIRECTOR_SCHEDULED_POST_INTAKE_ENABLED" in method
    assert '"recover_scheduled_post_director_claims"' not in method
    assert '"list_due_scheduled_posts_for_director"' in method
    assert '"claim_scheduled_post_for_director"' in method
    assert '"p_workspace_id": workspace_id' in method
    assert '"p_brand_id": brand_id' in method
    assert "create_scheduled_post_job" in method
    assert "scheduled_post_id=source_id" in method
    assert '"_source_claim": {"lease_token": lease_token}' in method
    assert '"director.scheduled_content_mission.requested"' in method
    assert "_trigger_workflow" not in method


def test_scheduled_post_job_service_uses_deterministic_tenant_scoped_identity():
    model = Path("models/automation_job.py").read_text()
    service = Path("services/job_service.py").read_text()
    assert "def for_scheduled_post(" in model
    assert 'stable_identity = f"{workspace}|{brand}|{source_id}"' in model
    assert "async def create_scheduled_post_job(" in service
    assert "brand_id=brand_id" in service
    assert "workspace_id=workspace_id" in service
