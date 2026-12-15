from pathlib import Path


def test_authorization_rejection_is_only_exempt_when_provider_was_not_reached():
    migration = Path(
        "migrations/20261214100000_allow_authorization_rejected_failed_job_sweep.sql"
    ).read_text()

    assert "decision_authorization_invalid" in migration
    assert "step->'detail'->>'raw_status'" in migration
    assert "= 'approval_required'" in migration
    assert "platform_post_id" in migration
    assert "action_execution_id" in migration
    assert "STALE_JOB" in migration


def test_failed_job_sweep_keeps_service_role_only_execution():
    migration = Path(
        "migrations/20261214100000_allow_authorization_rejected_failed_job_sweep.sql"
    ).read_text()

    assert "auth.jwt() ->> 'role'" in migration
    assert "service_role_required" in migration
    assert "REVOKE ALL ON FUNCTION public.sweep_failed_automation_jobs(INTEGER)" in migration
    assert "GRANT EXECUTE ON FUNCTION public.sweep_failed_automation_jobs(INTEGER)" in migration
