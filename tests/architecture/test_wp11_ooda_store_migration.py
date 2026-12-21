from pathlib import Path


def test_ooda_migration_uses_scoped_rpc_only_persistence():
    root = Path(__file__).resolve().parents[2]
    sql = (root / "migrations" / "240_director_ooda_durable_learning.sql").read_text()
    normalized = " ".join(sql.lower().split())

    for table in (
        "director_ooda_learning_signals",
        "director_ooda_policy_proposals",
        "director_ooda_policy_proposal_events",
    ):
        assert f"alter table public.{table} enable row level security" in normalized
        assert f"revoke all on table public.{table} from public, anon, authenticated, service_role" in normalized

    assert "unique (workspace_id, cycle_id)" in normalized
    assert "request_fingerprint" in normalized
    assert "v_mission.task_ids @> jsonb_build_array(v_task_id)" in normalized
    assert "director_ooda_mission_scope_not_found" in normalized
    assert "director_ooda_task_outside_mission" in normalized
    assert "director_ooda_signal_replay_conflict" in normalized
    assert "director_ooda_proposal_status_conflict" in normalized
    assert "director_ooda_proposal_event_replay_conflict" in normalized
    assert "grant execute on function public.record_director_ooda_learning_signal" in normalized
    assert "grant execute on function public.transition_director_ooda_policy_proposal" in normalized
    assert "execution_authority_granted" in normalized
    assert "kdo.verification-record.v1" in normalized
    assert "verification_record" in normalized
    assert "ed25519:%" in normalized
    assert "verifier_id" in normalized
    assert "create table if not exists public.director_ooda_policy_proposal_events" in normalized
