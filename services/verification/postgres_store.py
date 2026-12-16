"""Least-privilege append-only PostgreSQL store for verifier-signed records.

This repository is intended to run only in the isolated Verification Engine
workload. It never falls back to Supabase service_role or Director credentials.
"""
from __future__ import annotations

import json
import os
from contextlib import contextmanager
from typing import Any, Iterator

from services.director.evidence_verification import (
    VerificationRecord,
    VerificationContractError,
    verification_binding_hash,
)


class VerificationStoreUnavailable(RuntimeError):
    """The dedicated verification ledger is not configured or reachable."""


class VerificationRecordConflict(VerificationStoreUnavailable):
    """A verification ID is already bound to different signed content."""


class PostgresVerificationRecordStore:
    """Append-only store using a dedicated kdo_verification_writer login."""

    def __init__(self, connection_factory=None, *, database_url: str | None = None):
        self._database_url = (
            database_url if database_url is not None
            else os.getenv("KDO_VERIFICATION_DATABASE_URL", "")
        ).strip()
        self._connection_factory = connection_factory
        if not self._database_url and self._connection_factory is None:
            raise VerificationStoreUnavailable(
                "KDO_VERIFICATION_DATABASE_URL is required; privileged fallback is forbidden"
            )

    def _connect(self):
        if self._connection_factory is not None:
            return self._connection_factory()
        try:
            import psycopg
            return psycopg.connect(self._database_url, connect_timeout=5)
        except Exception as exc:
            raise VerificationStoreUnavailable(
                "could not connect to the restricted verification ledger"
            ) from exc

    @contextmanager
    def _transaction(self, workspace_id: str) -> Iterator[Any]:
        workspace = str(workspace_id or "").strip()
        if not workspace:
            raise ValueError("workspace_id is required")
        connection = self._connect()
        try:
            with connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        """SELECT (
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
                    )
                    role_state = cursor.fetchone()
                    if (
                        not role_state or role_state[0] or not role_state[1]
                        or role_state[2] or not role_state[3] or not role_state[4]
                    ):
                        raise VerificationStoreUnavailable(
                            "database login must be a least-privilege member of kdo_verification_writer only"
                        )
                    cursor.execute(
                        """SELECT workspace_id, enabled
                             FROM public.kdo_verification_workspace_bindings
                            WHERE database_role_name = session_user::text"""
                    )
                    workspace_binding = cursor.fetchone()
                    if (
                        not workspace_binding
                        or str(workspace_binding[0]) != workspace
                        or workspace_binding[1] is not True
                    ):
                        raise VerificationStoreUnavailable(
                            "database login is not bound to the requested workspace"
                        )
                    cursor.execute(
                        "SELECT set_config('app.workspace_id', %s, true)",
                        (workspace,),
                    )
                    yield cursor
        finally:
            connection.close()

    @staticmethod
    def _validate_record(record: VerificationRecord) -> str:
        if not isinstance(record, VerificationRecord):
            raise VerificationContractError("verification_record_required")
        if (
            not record.signature
            or not record.signer_key_id
            or record.signer_key_id != record.verifier_id
            or not record.independent
            or not record.producer_id
            or record.producer_id == record.verifier_id
        ):
            raise VerificationContractError(
                "verification_store_requires_signed_independent_record"
            )
        return verification_binding_hash(record)

    @staticmethod
    def _decode_record(value: Any) -> VerificationRecord:
        if isinstance(value, str):
            value = json.loads(value)
        return VerificationRecord.from_mapping(value)

    def persist(self, record: VerificationRecord) -> None:
        """Insert once; identical retries are idempotent, changed content conflicts."""
        record_hash = self._validate_record(record)
        workspace = record.workspace_id
        with self._transaction(workspace) as cursor:
            cursor.execute(
                """INSERT INTO public.kdo_verification_records
                       (verification_id, workspace_id, mission_id, task_id,
                        verifier_id, producer_id, signer_key_id, result,
                        record_hash, record_json, verified_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
                   ON CONFLICT (verification_id) DO NOTHING""",
                (
                    record.verification_id, workspace, record.mission_id,
                    record.task_id, record.verifier_id, record.producer_id,
                    record.signer_key_id, record.result, record_hash,
                    json.dumps(record.to_dict(), sort_keys=True, separators=(",", ":")),
                    record.verified_at,
                ),
            )
            if cursor.rowcount == 1:
                return
            cursor.execute(
                """SELECT workspace_id, mission_id, task_id, record_hash
                     FROM public.kdo_verification_records
                    WHERE verification_id = %s
                      AND workspace_id = %s
                      AND mission_id = %s
                      AND task_id = %s""",
                (
                    record.verification_id, workspace,
                    record.mission_id, record.task_id,
                ),
            )
            existing = cursor.fetchone()
            if existing is None or str(existing[3]) != record_hash:
                raise VerificationRecordConflict(
                    "verification_id_already_bound_to_different_record_or_scope"
                )

    def get(
        self, *, workspace_id: str, mission_id: str, task_id: str,
        verification_id: str,
    ) -> VerificationRecord | None:
        workspace = str(workspace_id or "").strip()
        mission = str(mission_id or "").strip()
        task = str(task_id or "").strip()
        identifier = str(verification_id or "").strip()
        if not all((workspace, mission, task, identifier)):
            raise ValueError("workspace_id, mission_id, task_id and verification_id are required")
        with self._transaction(workspace) as cursor:
            cursor.execute(
                """SELECT record_json, record_hash
                     FROM public.kdo_verification_records
                    WHERE workspace_id = %s AND mission_id = %s
                      AND task_id = %s AND verification_id = %s""",
                (workspace, mission, task, identifier),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            record = self._decode_record(row[0])
            if (
                record.workspace_id != workspace
                or record.mission_id != mission
                or record.task_id != task
                or verification_binding_hash(record) != str(row[1])
            ):
                raise VerificationStoreUnavailable(
                    "persisted verification record failed integrity or scope validation"
                )
            return record


__all__ = [
    "PostgresVerificationRecordStore",
    "VerificationRecordConflict",
    "VerificationStoreUnavailable",
]
