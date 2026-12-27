from pathlib import Path


def test_scheduled_post_finalizer_accepts_director_pending_and_enforces_tenant_scope():
    source = Path("core/publish_outbox.py").read_text()
    start = source.index("    def _finalize_scheduled_post(")
    end = source.index("    # ── Item processing", start)
    method = source[start:end]
    assert '.eq("id", scheduled_post_id)' in method
    assert '.eq("workspace_id", item.workspace_id)' in method
    assert '.eq("brand_id", item.brand_id)' in method
    assert '"director_pending"' in method
