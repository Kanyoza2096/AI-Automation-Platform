from pathlib import Path


def test_director_handoff_binds_admitted_scheduled_post_to_exact_publish_payload():
    api = Path("services/director/api.py").read_text()
    helper_start = api.index("def _director_handoff_authorization_parameters(")
    helper_end = api.index("\ndef _publication_projection(", helper_start)
    helper = api[helper_start:helper_end]
    endpoint_start = api.index('@app.post("/missions/{mission_id}/orchestration/publish/handoff")')
    endpoint = api[endpoint_start:]

    assert "scheduled_post_id: str | None = None" in helper
    assert "scheduled_post_id=scheduled_post_id" in helper
    assert 'plan.get("source_record")' in endpoint
    assert '.eq( "status", "director_pending" )' in " ".join(endpoint.split())
    assert '.eq("director_request_id", str(plan.get("request_id") or ""))' in endpoint
    assert '.eq("director_automation_job_id", str(automation_job_id or ""))' in endpoint
    assert 'async def ensure_scheduled_post_outbox_link' in endpoint
    assert 'update( {"outbox_id": outbox_id_value} )' in " ".join(endpoint.split())
    assert 'source_row.get("caption") != scheduled_post_source.get("caption")' in endpoint
    assert 'scheduled_post_id=scheduled_post_id' in endpoint
    assert 'handoff_evidence["source_record"] = dict(scheduled_post_source)' in endpoint
    assert '"scheduled_post_source_sha256"' in endpoint


def test_outbox_revalidates_scheduled_post_source_before_provider_action():
    outbox = Path("core/publish_outbox.py").read_text()
    start = outbox.index("    def _validate_director_handoff(")
    end = outbox.index("    def _job_service(", start)
    validator = outbox[start:end]

    assert 'source_record = handoff.get("source_record")' in validator
    assert 'action_parameters.get("scheduled_post_id") != scheduled_post_id' in validator
    assert '.eq( "status", "director_pending" )' in " ".join(validator.split())
    assert '.eq("director_request_id", str(handoff.get("source_request_id")))' in validator
    assert '.eq( "director_automation_job_id", str(item.automation_job_id or "") )' in " ".join(validator.split())
    assert 'source_row.get("outbox_id") not in (None, "", item.id)' in validator
    assert 'source_row.get("caption") != source_record.get("caption")' in validator
    assert 'scheduled_post_source_sha256' in validator
    assert 'scheduled_post_id=(item.payload or {}).get("scheduled_post_id")' in validator
