from pathlib import Path


def test_archive_action_outbox_lookup_index_matches_the_live_query():
    migration = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "20261215130000_action_outbox_archive_lookup_index.sql"
    )
    sql = " ".join(migration.read_text(encoding="utf-8").lower().split())

    assert "create index if not exists idx_action_outbox_workspace_publish_job" in sql
    assert (
        "on public.action_outbox "
        "(workspace_id, (parameters ->> 'automation_job_id'))"
    ) in sql
    assert "where action_type = 'publish_content'" in sql
    assert "create index concurrently" not in sql
