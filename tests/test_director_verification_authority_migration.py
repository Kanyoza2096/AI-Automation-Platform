from pathlib import Path


def test_director_verification_authority_audit_event_is_allowed_without_granting_authority():
    migration = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "20261218130000_director_verification_authority_audit_event.sql"
    ).read_text(encoding="utf-8")

    assert "director_verification_authority_granted" in migration
    assert "ALTER TABLE public.agent_workload_identity_audit" in migration
    assert "DROP CONSTRAINT IF EXISTS agent_workload_identity_audit_event_type_check" in migration
    assert "ADD CONSTRAINT agent_workload_identity_audit_event_type_check" in migration
    assert "INSERT INTO" not in migration
    assert "UPDATE public.agent_identities" not in migration
    assert "INSERT INTO public.agent_capability_permissions" not in migration
    assert migration.count("COMMIT;") == 1
    assert not migration.split("COMMIT;", 1)[1].strip()
