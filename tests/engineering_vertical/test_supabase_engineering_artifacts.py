import hashlib
from datetime import datetime, timezone

import pytest

from services.kdo_engineering_artifacts import (
    EngineeringArtifactConflict,
    EngineeringArtifactError,
    EngineeringArtifactNotFound,
)
from services.kdo_engineering_supabase_artifacts import SupabaseEngineeringArtifactRepository


class FakeBucket:
    def __init__(self):
        self.objects = {}
        self.removed = []
        self.fail_upload = False

    def upload(self, path, content, *, file_options):
        assert file_options["upsert"] == "false"
        assert file_options["content-type"]
        if self.fail_upload:
            raise RuntimeError("storage unavailable")
        if path in self.objects:
            raise RuntimeError("object already exists")
        self.objects[path] = bytes(content)

    def download(self, path):
        if path not in self.objects:
            raise FileNotFoundError(path)
        return self.objects[path]

    def remove(self, paths):
        self.removed.extend(paths)
        for path in paths:
            self.objects.pop(path, None)


class FakeStorage:
    def __init__(self):
        self.bucket = FakeBucket()

    def from_(self, name):
        assert name == "kdo-engineering-artifacts"
        return self.bucket


class FakeCursor:
    def __init__(self, database):
        self.database = database
        self.result = None
        self.rows = []
        self.rowcount = 0

    def execute(self, statement, params):
        sql = " ".join(statement.split())
        if sql.startswith("INSERT INTO public.kdo_engineering_artifacts"):
            (artifact_id, tenant, workspace, task, kind, filename, relative_path,
             base_revision, digest, size_bytes, storage_ref, metadata_json) = params
            if artifact_id in self.database.rows:
                raise RuntimeError("duplicate artifact")
            self.database.rows[artifact_id] = {
                "artifact_id": artifact_id,
                "tenant_id": tenant,
                "workspace_id": workspace,
                "task_id": task,
                "kind": kind,
                "filename": filename,
                "relative_path": relative_path,
                "base_revision": base_revision,
                "sha256": digest,
                "size_bytes": size_bytes,
                "storage_ref": storage_ref,
                "metadata_json": metadata_json,
                "created_at": datetime.now(timezone.utc),
            }
            self.rowcount = 1
            return
        if sql.startswith("SELECT") and "WHERE artifact_id=" in sql:
            artifact_id, tenant, workspace, task = params
            row = self.database.rows.get(artifact_id)
            self.result = row if row and (
                row["tenant_id"], row["workspace_id"], row["task_id"]
            ) == (tenant, workspace, task) else None
            return
        if sql.startswith("SELECT") and "WHERE task_id=" in sql:
            task, tenant, workspace, limit = params
            matching = [
                row for row in self.database.rows.values()
                if (row["task_id"], row["tenant_id"], row["workspace_id"]) ==
                   (task, tenant, workspace)
            ]
            matching.sort(key=lambda row: (str(row["created_at"]), row["artifact_id"]), reverse=True)
            self.rows = matching[:limit]
            return
        raise AssertionError(f"unexpected SQL: {sql}")

    def fetchone(self):
        return self.result

    def fetchall(self):
        return self.rows

    def close(self):
        pass


class FakeConnection:
    def __init__(self, database):
        self.database = database
        self.committed = False

    def cursor(self):
        return FakeCursor(self.database)

    def commit(self):
        self.committed = True

    def rollback(self):
        pass

    def close(self):
        pass


class FakeDatabase:
    def __init__(self):
        self.rows = {}

    def connect(self):
        return FakeConnection(self)


def repository(*, limit=1_000):
    database = FakeDatabase()
    storage = FakeStorage()
    service = SupabaseEngineeringArtifactRepository(
        connection_factory=database.connect,
        storage_client=type("Client", (), {"storage": storage})(),
        max_artifact_bytes=limit,
    )
    return service, database, storage


def test_private_storage_artifact_round_trip_and_digest():
    service, database, storage = repository()
    payload = b"diff --git a/app.py b/app.py\n+VALUE = 2\n"
    item = service.put(
        tenant_id="tenant-a",
        workspace_id="workspace-a",
        task_id="task-a",
        kind="patch",
        filename="change.patch",
        relative_path="app.py",
        content=payload,
        metadata={"provider": "daytona", "release_authorized": False},
    )
    manifest, recovered = service.get(
        item.artifact_id,
        tenant_id="tenant-a",
        workspace_id="workspace-a",
        task_id="task-a",
    )
    assert recovered == payload
    assert manifest.sha256 == hashlib.sha256(payload).hexdigest()
    assert manifest.size_bytes == len(payload)
    assert manifest.metadata == {"provider": "daytona", "release_authorized": False}
    assert item.artifact_id in database.rows
    assert len(storage.bucket.objects) == 1
    assert next(iter(storage.bucket.objects)).startswith(
        "tenant-a/workspace-a/task-a/kdo-art-"
    )


def test_artifact_reads_are_scoped_to_tenant_workspace_and_task():
    service, _, _ = repository()
    item = service.put(
        tenant_id="tenant-a", workspace_id="workspace-a", task_id="task-a",
        kind="test_log", filename="pytest.log", content=b"passed",
    )
    for scope in (
        {"tenant_id": "tenant-b", "workspace_id": "workspace-a", "task_id": "task-a"},
        {"tenant_id": "tenant-a", "workspace_id": "workspace-b", "task_id": "task-a"},
        {"tenant_id": "tenant-a", "workspace_id": "workspace-a", "task_id": "task-b"},
    ):
        with pytest.raises(EngineeringArtifactNotFound):
            service.get(item.artifact_id, **scope)


def test_storage_bytes_are_verified_against_postgres_manifest():
    service, _, storage = repository()
    item = service.put(
        tenant_id="t", workspace_id="w", task_id="x",
        kind="build_log", filename="build.log", content=b"original",
    )
    key = next(iter(storage.bucket.objects))
    storage.bucket.objects[key] = b"tampered"
    with pytest.raises(EngineeringArtifactConflict, match="artifact_integrity_check_failed"):
        service.get(item.artifact_id, tenant_id="t", workspace_id="w", task_id="x")


def test_artifact_inputs_are_bounded_and_scope_path_segments_reject_traversal():
    service, _, _ = repository(limit=3)
    with pytest.raises(EngineeringArtifactError, match="artifact_size_limit_exceeded"):
        service.put(
            tenant_id="t", workspace_id="w", task_id="x", kind="test_log",
            filename="test.log", content=b"four",
        )
    with pytest.raises(EngineeringArtifactError, match="tenant_id_invalid"):
        service.put(
            tenant_id="../other", workspace_id="w", task_id="x", kind="test_log",
            filename="test.log", content=b"ok",
        )
    with pytest.raises(EngineeringArtifactError, match="unsafe_artifact_path"):
        service.put(
            tenant_id="t", workspace_id="w", task_id="x", kind="patch",
            filename="change.patch", relative_path="../secret", content=b"diff",
        )


def test_storage_upload_failure_does_not_create_metadata():
    service, database, storage = repository()
    storage.bucket.fail_upload = True
    with pytest.raises(EngineeringArtifactError, match="artifact_persistence_failed"):
        service.put(
            tenant_id="t", workspace_id="w", task_id="x", kind="test_log",
            filename="test.log", content=b"ok",
        )
    assert database.rows == {}
    assert storage.bucket.objects == {}


def test_metadata_insert_failure_removes_unreferenced_uploaded_object():
    service, database, storage = repository()

    class FailingCursor(FakeCursor):
        def execute(self, statement, params):
            if "INSERT INTO public.kdo_engineering_artifacts" in statement:
                raise RuntimeError("database rejected insert")
            return super().execute(statement, params)

    class FailingConnection(FakeConnection):
        def cursor(self):
            return FailingCursor(self.database)

    service._connection_factory = lambda: FailingConnection(database)
    with pytest.raises(EngineeringArtifactError, match="artifact_persistence_failed"):
        service.put(
            tenant_id="t", workspace_id="w", task_id="x", kind="test_log",
            filename="test.log", content=b"ok",
        )
    assert database.rows == {}
    assert storage.bucket.objects == {}
    assert len(storage.bucket.removed) == 1


def test_list_task_returns_only_matching_scope():
    service, _, _ = repository()
    service.put(
        tenant_id="t", workspace_id="w", task_id="same",
        kind="test_log", filename="a.log", content=b"a",
    )
    service.put(
        tenant_id="other", workspace_id="w", task_id="same",
        kind="test_log", filename="b.log", content=b"b",
    )
    assert len(service.list_task("same", tenant_id="t", workspace_id="w")) == 1
    with pytest.raises(EngineeringArtifactError, match="limit_must_be_between_1_and_500"):
        service.list_task("same", tenant_id="t", workspace_id="w", limit=0)
