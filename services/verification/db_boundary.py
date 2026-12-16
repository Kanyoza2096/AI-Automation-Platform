"""Least-privilege, workspace-bound database login checks for the verifier.

Every verifier database operation must run under one dedicated LOGIN per
workspace. The login may be a member of ``kdo_verification_writer`` only, must
not bypass RLS or create roles/databases, and must be bound to exactly one
workspace in ``kdo_verification_workspace_bindings``. These checks are executed
inside the same transaction that later pins ``app.workspace_id``, so a caller
cannot switch tenants after the binding was proven.
"""
from __future__ import annotations

from typing import Any

VERIFICATION_DB_ROLE = "kdo_verification_writer"

ROLE_STATE_QUERY = """SELECT (
               NOT r.rolcanlogin OR r.rolsuper OR r.rolbypassrls OR NOT r.rolinherit
               OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication
           ),
           pg_has_role(session_user, 'kdo_verification_writer', 'member'),
           pg_has_role(session_user, 'service_role', 'member'),
           NOT EXISTS (
               SELECT 1 FROM pg_auth_members AS m
               JOIN pg_roles AS granted ON granted.oid = m.roleid
               WHERE m.member = r.oid
                 AND granted.rolname <> 'kdo_verification_writer'
           ),
           NOT EXISTS (
               SELECT 1 FROM pg_auth_members AS m
               WHERE m.member = (
                   SELECT oid FROM pg_roles
                   WHERE rolname = 'kdo_verification_writer'
               )
           )
      FROM pg_roles AS r
     WHERE r.rolname = session_user::text"""

WORKSPACE_BINDING_QUERY = """SELECT workspace_id, enabled
      FROM public.kdo_verification_workspace_bindings
     WHERE database_role_name = session_user::text"""


class WorkspaceDatabaseBoundaryError(RuntimeError):
    """The current database login is not a least-privilege workspace verifier."""


def _as_text(value: Any) -> str:
    return str(value or "").strip()


def assert_verification_role(cursor: Any) -> None:
    """Prove the login is a restricted member of ``kdo_verification_writer``."""
    cursor.execute(ROLE_STATE_QUERY)
    role_state = cursor.fetchone()
    if (
        not role_state
        or role_state[0]
        or not role_state[1]
        or role_state[2]
        or not role_state[3]
        or not role_state[4]
    ):
        raise WorkspaceDatabaseBoundaryError(
            "database login must be a least-privilege member of "
            "kdo_verification_writer only"
        )


def assert_workspace_bound_verification_login(cursor: Any, workspace_id: str) -> str:
    """Prove the login is a restricted verifier bound to ``workspace_id``.

    Executes exactly three statements: the role-state read, the workspace
    binding read, and the transaction-local ``app.workspace_id`` pin. Callers
    must not issue their own writes before this check.
    """
    workspace = _as_text(workspace_id)
    if not workspace:
        raise WorkspaceDatabaseBoundaryError("workspace_id is required")

    assert_verification_role(cursor)

    cursor.execute(WORKSPACE_BINDING_QUERY)
    binding = cursor.fetchone()
    if (
        not binding
        or _as_text(binding[0]) != workspace
        or binding[1] is not True
    ):
        raise WorkspaceDatabaseBoundaryError(
            "database login is not bound to the requested workspace"
        )

    cursor.execute("SELECT set_config('app.workspace_id', %s, true)", (workspace,))
    return workspace


def assert_read_only_transaction(cursor: Any) -> None:
    """Reject accidental writes on a connection used only for source reads."""
    cursor.execute("SET TRANSACTION READ ONLY")


__all__ = [
    "ROLE_STATE_QUERY",
    "VERIFICATION_DB_ROLE",
    "WORKSPACE_BINDING_QUERY",
    "WorkspaceDatabaseBoundaryError",
    "assert_read_only_transaction",
    "assert_verification_role",
    "assert_workspace_bound_verification_login",
]
