"""Contract test for the non-applied verified-outcome projection migration.

Guards the invariants a future operator migration must preserve: FK to the
signed ledger, workspace RLS, append-only immutability, canonical attribution
constraints, and the absence of any Director/service_role grant.
"""
from __future__ import annotations

import re
from pathlib import Path

MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "20261221120000_kdo_verified_outcomes.sql"
)


def migration_text() -> str:
    return MIGRATION.read_text(encoding="utf-8")


def test_migration_exists():
    assert MIGRATION.is_file()


def test_binds_each_row_to_a_signed_verification_record():
    text = migration_text()
    assert "REFERENCES public.kdo_verification_records (verification_id)" in text
    assert "verification_id TEXT PRIMARY KEY" in text


def test_enforces_canonical_attribution_and_independence():
    text = migration_text()
    assert "engine_id = producer_id" in text
    assert "verifier_id <> producer_id" in text
    assert "result IN ('PASS', 'FAIL')" in text


def test_enables_forced_workspace_rls():
    text = migration_text()
    assert "ENABLE ROW LEVEL SECURITY" in text
    assert "FORCE ROW LEVEL SECURITY" in text
    assert "current_setting('app.workspace_id', true)" in text
    assert "session_user::text" in text
    assert "kdo_verification_workspace_bindings" in text


def test_rows_are_append_only():
    text = migration_text()
    assert "BEFORE UPDATE OR DELETE ON public.kdo_verified_outcomes" in text
    assert "kdo_verified_outcomes_are_append_only" in text


def test_only_the_isolated_writer_role_is_granted():
    text = migration_text()
    assert "GRANT SELECT, INSERT ON TABLE public.kdo_verified_outcomes" in text
    assert "TO kdo_verification_writer" in text
    # No privilege is ever granted to Director or service_role.
    assert not re.search(r"GRANT[^;]*\bservice_role\b", text, re.IGNORECASE)
    assert not re.search(r"GRANT[^;]*\bdirector\b", text, re.IGNORECASE)
    assert "REVOKE ALL ON TABLE public.kdo_verified_outcomes" in text


def test_migration_is_ddl_only_and_not_data_mutating():
    text = migration_text()
    # It must not insert, update or delete rows of application data.
    assert not re.search(r"^\s*INSERT\s+INTO", text, re.IGNORECASE | re.MULTILINE)
    assert not re.search(r"^\s*UPDATE\s+public\.", text, re.IGNORECASE | re.MULTILINE)
    assert not re.search(r"^\s*DELETE\s+FROM", text, re.IGNORECASE | re.MULTILINE)


def test_declares_it_is_not_applied_by_this_change():
    text = migration_text().lower()
    assert "not applied" in text
