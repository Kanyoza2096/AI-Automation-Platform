"""Private Supabase Storage adapter for durable KDO engineering artifacts.

The service-role Storage client is injected by the trusted host. All reads and
writes are additionally scoped by tenant, workspace, and task in the metadata
table. This module does not grant authorization or make release decisions.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import re
import uuid
from typing import Any, Callable

from services.kdo_engineering_artifacts import (
    EngineeringArtifact,
    EngineeringArtifactConflict,
    EngineeringArtifactError,
    EngineeringArtifactNotFound,
)

_TABLE = "public.kdo_engineering_artifacts"
_ALLOWED_KINDS = {
    "repository_snapshot", "patch", "test_log", "build_log", "review_report",
}
_CONTENT_TYPES = {
    "repository_snapshot": "application/gzip",
    "patch": "text/x-diff",
    "test_log": "text/plain",
    "build_log": "text/plain",
    "review_report": "application/json",
}
_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def _scope_segment(value: str, field: str) -> str:
    if (
        not isinstance(value, str)
        or not _SEGMENT.fullmatch(value.strip())
        or value.strip() in {".", ".."}
    ):
        raise EngineeringArtifactError(f"{field}_invalid")
    return value.strip()


def _metadata_object(value: Any) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise EngineeringArtifactError("metadata_must_be_object")
    try:
        return json.loads(json.dumps(value, sort_keys=True, separators=(",", ":")))
    except (TypeError, ValueError) as exc:
        raise EngineeringArtifactError("metadata_not_json_serializable") from exc


def _row_dict(cursor: Any, row: Any) -> dict[str, Any] | None:
    if row is None:
        return None
    if isinstance(row, dict) or hasattr(row, "keys"):
        return dict(row)
    names = [getattr(column, "name", None) or column[0] for column in (cursor.description or ())]
    return dict(zip(names, row))


def _manifest(row: dict[str, Any]) -> EngineeringArtifact:
    metadata = row.get("metadata_json") or {}
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except (TypeError, ValueError) as exc:
            raise EngineeringArtifactConflict("artifact_metadata_corrupt") from exc
    if not isinstance(metadata, dict):
        raise EngineeringArtifactConflict("artifact_metadata_corrupt")
    created = row.get("created_at")
    if hasattr(created, "isoformat"):
        created = created.isoformat()
    return EngineeringArtifact(
        artifact_id=str(row["artifact_id"]),
        tenant_id=str(row["tenant_id"]),
        workspace_id=str(row["workspace_id"]),
        task_id=str(row["task_id"]),
        kind=row["kind"],
        filename=str(row["filename"]),
        relative_path=row.get("relative_path"),
        base_revision=row.get("base_revision"),
        sha256=str(row["sha256"]).strip(),
        size_bytes=int(row["size_bytes"]),
        created_at=str(created or ""),
        metadata=metadata,
    )


class SupabaseEngineeringArtifactRepository:
    """Store immutable artifact bytes privately and scope their manifests in Postgres.

    Storage objects are uploaded before the metadata row is committed. If the
    metadata insert fails before commit begins, the new object is removed. If
    commit itself has an ambiguous outcome, the object is deliberately retained
    rather than risking deletion of bytes referenced by a committed row.
    """

    def __init__(
        self,
        *,
        connection_factory: Callable[[], Any],
        storage_client: Any,
        bucket: str = "kdo-engineering-artifacts",
        max_artifact_bytes: int = 15_000_000,
    ) -> None:
        if not callable(connection_factory):
            raise EngineeringArtifactError("postgres_connection_factory_required")
        if storage_client is None or getattr(storage_client, "storage", None) is None:
            raise EngineeringArtifactError("supabase_storage_client_required")
        if not isinstance(bucket, str) or not _SEGMENT.fullmatch(bucket):
            raise EngineeringArtifactError("artifact_bucket_invalid")
        if (
            isinstance(max_artifact_bytes, bool)
            or not isinstance(max_artifact_bytes, int)
            or not 1 <= max_artifact_bytes <= 50_000_000
        ):
            raise EngineeringArtifactError("artifact_size_limit_invalid")
        self._connection_factory = connection_factory
        self._storage_client = storage_client
        self.bucket = bucket
        self.max_artifact_bytes = max_artifact_bytes

    def _bucket(self) -> Any:
        try:
            return self._storage_client.storage.from_(self.bucket)
        except Exception as exc:
            raise EngineeringArtifactError("artifact_bucket_unavailable") from exc

    @staticmethod
    def _filename(value: str) -> str:
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value.strip()) > 255
            or "/" in value
            or "\\" in value
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
        ):
            raise EngineeringArtifactError("artifact_filename_invalid")
        return value.strip()

    def put(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        task_id: str,
        kind: str,
        filename: str,
        content: bytes,
        base_revision: str | None = None,
        relative_path: str | None = None,
        metadata: dict | None = None,
    ) -> EngineeringArtifact:
        tenant = _scope_segment(tenant_id, "tenant_id")
        workspace = _scope_segment(workspace_id, "workspace_id")
        task = _scope_segment(task_id, "task_id")
        filename = self._filename(filename)
        if kind not in _ALLOWED_KINDS:
            raise EngineeringArtifactError("unsupported_artifact_kind")
        if not isinstance(content, bytes):
            raise EngineeringArtifactError("content_must_be_bytes")
        if len(content) > self.max_artifact_bytes:
            raise EngineeringArtifactError("artifact_size_limit_exceeded")
        if kind == "patch" and not content:
            raise EngineeringArtifactError("empty_patch_rejected")
        if kind == "repository_snapshot" and not base_revision:
            raise EngineeringArtifactError("snapshot_base_revision_required")
        if base_revision is not None and (
            not isinstance(base_revision, str) or not base_revision.strip() or "\x00" in base_revision
        ):
            raise EngineeringArtifactError("base_revision_invalid")
        if relative_path is not None:
            normalized_path = relative_path.replace("\\", "/") if isinstance(relative_path, str) else ""
            if (
                not isinstance(relative_path, str)
                or not relative_path.strip()
                or normalized_path.startswith("/")
                or "\x00" in relative_path
                or any(part in {"", ".", ".."} for part in normalized_path.split("/"))
                or len(relative_path) > 1024
            ):
                raise EngineeringArtifactError("unsafe_artifact_path")
            relative_path = normalized_path
        normalized_metadata = _metadata_object(metadata)
        digest = hashlib.sha256(content).hexdigest()
        artifact_id = "kdo-art-" + uuid.uuid4().hex
        storage_ref = f"{tenant}/{workspace}/{task}/{artifact_id}/{digest}"
        created_at = datetime.now(timezone.utc).isoformat()
        bucket = self._bucket()
        uploaded = False
        commit_attempted = False
        connection = cursor = None
        try:
            bucket.upload(
                storage_ref,
                content,
                file_options={
                    "content-type": _CONTENT_TYPES[kind],
                    "cache-control": "private, max-age=0",
                    "upsert": "false",
                },
            )
            uploaded = True
            connection = self._connection_factory()
            cursor = connection.cursor()
            cursor.execute(
                f"""INSERT INTO {_TABLE}
                    (artifact_id, tenant_id, workspace_id, task_id, kind, filename,
                     relative_path, base_revision, sha256, size_bytes, storage_ref, metadata_json)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)""",
                (
                    artifact_id, tenant, workspace, task, kind, filename,
                    relative_path, base_revision, digest, len(content), storage_ref,
                    json.dumps(normalized_metadata, sort_keys=True, separators=(",", ":")),
                ),
            )
            commit_attempted = True
            connection.commit()
        except Exception as exc:
            if connection is not None:
                try:
                    connection.rollback()
                except Exception:
                    pass
            if uploaded and not commit_attempted:
                try:
                    bucket.remove([storage_ref])
                except Exception:
                    pass
            if isinstance(exc, EngineeringArtifactError):
                raise
            raise EngineeringArtifactError("artifact_persistence_failed") from exc
        finally:
            if cursor is not None:
                try:
                    cursor.close()
                except Exception:
                    pass
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass

        return EngineeringArtifact(
            artifact_id=artifact_id,
            tenant_id=tenant,
            workspace_id=workspace,
            task_id=task,
            kind=kind,
            filename=filename,
            sha256=digest,
            size_bytes=len(content),
            created_at=created_at,
            base_revision=base_revision,
            relative_path=relative_path,
            metadata=normalized_metadata,
        )

    def get(
        self,
        artifact_id: str,
        *,
        tenant_id: str,
        workspace_id: str,
        task_id: str,
    ) -> tuple[EngineeringArtifact, bytes]:
        tenant = _scope_segment(tenant_id, "tenant_id")
        workspace = _scope_segment(workspace_id, "workspace_id")
        task = _scope_segment(task_id, "task_id")
        if not isinstance(artifact_id, str) or not re.fullmatch(r"kdo-art-[0-9a-f]{32}", artifact_id):
            raise EngineeringArtifactNotFound("engineering_artifact_not_found")
        connection = cursor = None
        try:
            connection = self._connection_factory()
            cursor = connection.cursor()
            cursor.execute(
                f"""SELECT artifact_id, tenant_id, workspace_id, task_id, kind, filename,
                           relative_path, base_revision, sha256, size_bytes, storage_ref,
                           metadata_json, created_at
                    FROM {_TABLE}
                    WHERE artifact_id=%s AND tenant_id=%s AND workspace_id=%s AND task_id=%s""",
                (artifact_id, tenant, workspace, task),
            )
            row = _row_dict(cursor, cursor.fetchone())
        except Exception as exc:
            raise EngineeringArtifactError("artifact_metadata_read_failed") from exc
        finally:
            if cursor is not None:
                try:
                    cursor.close()
                except Exception:
                    pass
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass
        if row is None:
            raise EngineeringArtifactNotFound("engineering_artifact_not_found")
        item = _manifest(row)
        expected_prefix = f"{tenant}/{workspace}/{task}/{artifact_id}/"
        storage_ref = row.get("storage_ref")
        if not isinstance(storage_ref, str) or not storage_ref.startswith(expected_prefix):
            raise EngineeringArtifactConflict("artifact_storage_scope_mismatch")
        try:
            content = self._bucket().download(storage_ref)
            if hasattr(content, "data"):
                content = content.data
        except Exception as exc:
            raise EngineeringArtifactConflict("artifact_storage_object_missing") from exc
        if isinstance(content, bytearray):
            content = bytes(content)
        if not isinstance(content, bytes):
            raise EngineeringArtifactConflict("artifact_storage_response_invalid")
        if len(content) != item.size_bytes or hashlib.sha256(content).hexdigest() != item.sha256:
            raise EngineeringArtifactConflict("artifact_integrity_check_failed")
        return item, content

    def list_task(
        self,
        task_id: str,
        *,
        tenant_id: str,
        workspace_id: str,
        limit: int = 100,
    ) -> list[EngineeringArtifact]:
        tenant = _scope_segment(tenant_id, "tenant_id")
        workspace = _scope_segment(workspace_id, "workspace_id")
        task = _scope_segment(task_id, "task_id")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise EngineeringArtifactError("limit_must_be_between_1_and_500")
        connection = cursor = None
        try:
            connection = self._connection_factory()
            cursor = connection.cursor()
            cursor.execute(
                f"""SELECT artifact_id, tenant_id, workspace_id, task_id, kind, filename,
                           relative_path, base_revision, sha256, size_bytes, storage_ref,
                           metadata_json, created_at
                    FROM {_TABLE}
                    WHERE task_id=%s AND tenant_id=%s AND workspace_id=%s
                    ORDER BY created_at DESC, artifact_id
                    LIMIT %s""",
                (task, tenant, workspace, limit),
            )
            rows = cursor.fetchall()
            return [_manifest(_row_dict(cursor, row)) for row in rows]
        except EngineeringArtifactError:
            raise
        except Exception as exc:
            raise EngineeringArtifactError("artifact_metadata_list_failed") from exc
        finally:
            if cursor is not None:
                try:
                    cursor.close()
                except Exception:
                    pass
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass
