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


def test_ooda_getters_are_workspace_scoped_and_id_only_overloads_removed():
    root = Path(__file__).resolve().parents[2]
    sql = (root / "migrations" / "241_director_ooda_rpc_workspace_scoping.sql").read_text()
    normalized = " ".join(sql.lower().split())

    # The id-only overloads are dropped, not left as a parallel back door.
    assert "drop function if exists public.get_director_ooda_learning_signal(text)" in normalized
    assert "drop function if exists public.get_director_ooda_policy_proposal(text)" in normalized

    # Both getters now require a trusted workspace and filter on it.
    assert "get_director_ooda_learning_signal( p_workspace_id text, p_signal_id text )" in normalized
    assert "get_director_ooda_policy_proposal( p_workspace_id text, p_proposal_id text )" in normalized
    assert "where signal_id = p_signal_id and workspace_id = p_workspace_id" in normalized
    assert "where proposal_id = p_proposal_id and workspace_id = p_workspace_id" in normalized

    # Scoped variants are the only ones granted to service_role.
    assert "grant execute on function public.get_director_ooda_learning_signal(text, text) to service_role" in normalized
    assert "grant execute on function public.get_director_ooda_policy_proposal(text, text) to service_role" in normalized
    assert "revoke all on function public.get_director_ooda_learning_signal(text, text) from public, anon, authenticated" in normalized
    assert "revoke all on function public.get_director_ooda_policy_proposal(text, text) from public, anon, authenticated" in normalized
