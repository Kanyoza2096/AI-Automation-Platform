import hashlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from services.kdo_engineering_worker_bootstrap import ProductionWorkerConfig
from services.kdo_engineering_postgres_event_store import PostgresEngineeringEventStore
from services.kdo_engineering_staging_host import (
    StagingWorkerHostConfigurationError,
    _build_authenticated_workflow_authorizer,
    _project_ref_from_settings,
    _require_persistent_workspace_paths,
    _require_ephemeral_task_workspace_roots,
    _build_repository_artifact_adapters,
)


class FakeEventCursor:
    def __init__(self, connection):
        self.connection = connection
        self.one = None

    def execute(self, sql, params=None):
        if "SELECT sequence_no,event_hash" in sql:
            if self.connection.events:
                latest = self.connection.events[-1]
                self.one = (latest[4], latest[10])
            else:
                self.one = None
        elif "INSERT INTO public.kdo_engineering_console_events" in sql:
            self.connection.events.append((
                params[0], params[1], params[2], params[3], params[4],
                params[5], params[6], params[7], params[8], params[9], params[10],
            ))
        elif "SELECT event_id,task_id,tenant_id,workspace_id,sequence_no" in sql:
            after_sequence, limit = params[3], params[4]
            matching = [
                event for event in self.connection.events if event[4] > after_sequence
            ]
            self.connection.selected = matching[:limit]

    def fetchone(self):
        return self.one

    def fetchall(self):
        return self.connection.selected

    def close(self):
        pass


class FakeEventConnection:
    def __init__(self):
        self.events = []
        self.selected = []

    def cursor(self):
        return FakeEventCursor(self)

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


def test_postgres_event_store_preserves_full_scope_and_hash_chain():
    connection = FakeEventConnection()
    store = PostgresEngineeringEventStore(lambda: connection)

    first = store.append(
        task_id="task-1", tenant_id="tenant-1", workspace_id="workspace-1",
        event_type="worker.started", actor_id="worker-1", payload={"safe": True},
    )
    second = store.append(
        task_id="task-1", tenant_id="tenant-1", workspace_id="workspace-1",
        event_type="worker.finished", actor_id="worker-1", payload={"status": "ok"},
        expected_previous_hash=first["event_hash"],
    )

    assert first["tenant_id"] == "tenant-1"
    assert first["workspace_id"] == "workspace-1"
    assert first["sequence_no"] == 1
    assert second["sequence_no"] == 2
    assert second["previous_hash"] == first["event_hash"]
    assert store.verify_chain(
        task_id="task-1", tenant_id="tenant-1", workspace_id="workspace-1"
    )


def test_postgres_event_store_rejects_wrong_previous_hash():
    connection = FakeEventConnection()
    store = PostgresEngineeringEventStore(lambda: connection)
    store.append(
        task_id="task-1", tenant_id="tenant-1", workspace_id="workspace-1",
        event_type="worker.started", actor_id="worker-1", payload={},
    )
    with pytest.raises(Exception, match="event_chain_compare_and_swap_conflict"):
        store.append(
            task_id="task-1", tenant_id="tenant-1", workspace_id="workspace-1",
            event_type="worker.finished", actor_id="worker-1", payload={},
            expected_previous_hash="wrong",
        )


def _worker_config():
    return ProductionWorkerConfig(
        enabled=True,
        database_url="postgresql://postgres.project-ref@aws-0-eu-west-1.pooler.supabase.com:5432/postgres",
        worker_id="worker-1", tenant_id="tenant-1",
        workspace_id="workspace-1", actor_id="token-1",
    )


def test_project_guard_requires_exact_staging_supabase_and_pooler_ref():
    settings = SimpleNamespace(
        environment="staging",
        supabase_url="https://project-ref.supabase.co",
    )
    assert _project_ref_from_settings(
        settings, _worker_config(),
        {"KDO_ENGINEERING_EXPECTED_SUPABASE_PROJECT_REF": "project-ref"},
    ) == "project-ref"


def test_project_guard_rejects_production_environment():
    settings = SimpleNamespace(
        environment="production",
        supabase_url="https://project-ref.supabase.co",
    )
    with pytest.raises(StagingWorkerHostConfigurationError, match="worker_environment_must_be_staging"):
        _project_ref_from_settings(
            settings, _worker_config(),
            {"KDO_ENGINEERING_EXPECTED_SUPABASE_PROJECT_REF": "project-ref"},
        )


class FakeQuery:
    def __init__(self, table, records):
        self.table_name = table
        self.records = records
        self.filters = {}

    def select(self, _columns):
        return self

    def eq(self, key, value):
        self.filters[key] = value
        return self

    def maybe_single(self):
        return self

    def execute(self):
        record = self.records.get(self.table_name)
        if record and all(record.get(key) == value for key, value in self.filters.items()):
            return SimpleNamespace(data=record)
        return SimpleNamespace(data=None)


class FakeDatabase:
    def __init__(self, token):
        token = dict(token)
        token["token_hash"] = hashlib.sha256(b"kny_test_secret").hexdigest()
        self.records = {
            "api_tokens": token,
            "workspaces": {"id": "workspace-1", "status": "active"},
        }

    def table(self, name):
        return FakeQuery(name, self.records)


class FakeScopeCursor:
    def execute(self, _sql, _params):
        pass

    def fetchone(self):
        return (True,)

    def close(self):
        pass


class FakeScopeConnection:
    def cursor(self):
        return FakeScopeCursor()

    def close(self):
        pass


def test_authenticated_workflow_authorizer_checks_actor_scope_role_and_token():
    token = {
        "id": "token-1", "workspace_id": "workspace-1",
        "name": "kdo-engineering-worker",
        "permissions": ["write"], "expires_at": (datetime.now(timezone.utc) + timedelta(days=90)).isoformat(), "revoked": False,
        "credential_purpose": "engineering_worker",
        "resource_constraints": {
            "tenant_id": "tenant-1",
            "allowed_actions": ["execute_build"],
        },
    }
    config = _worker_config()
    authorize = _build_authenticated_workflow_authorizer(
        db=FakeDatabase(token), config=config, worker_token="kny_test_secret",
        connection_factory=FakeScopeConnection,
    )
    assert authorize("token-1", "execute_build", "tenant-1", "workspace-1") is True
    assert authorize("other-token", "execute_build", "tenant-1", "workspace-1") is False
    assert authorize("token-1", "execute_build", "other-tenant", "workspace-1") is False
    assert authorize("token-1", "execute_build", "tenant-1", "other-workspace") is False
    assert authorize("token-1", "submit_plan", "tenant-1", "workspace-1") is False


def test_authenticated_workflow_authorizer_rejects_read_only_and_expired_tokens():
    config = _worker_config()
    read_only = {
        "id": "token-1", "workspace_id": "workspace-1",
        "name": "kdo-engineering-worker",
        "permissions": ["read"], "expires_at": None, "revoked": False,
        "credential_purpose": "engineering_worker",
        "resource_constraints": {
            "tenant_id": "tenant-1",
            "allowed_actions": ["execute_build"],
        },
    }
    authorize = _build_authenticated_workflow_authorizer(
        db=FakeDatabase(read_only), config=config, worker_token="kny_test_secret",
        connection_factory=FakeScopeConnection,
    )
    assert authorize("token-1", "execute_build", "tenant-1", "workspace-1") is False

    expired = {
        "id": "token-1", "workspace_id": "workspace-1",
        "name": "kdo-engineering-worker",
        "permissions": ["write"],
        "expires_at": (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
        "revoked": False,
        "credential_purpose": "engineering_worker",
        "resource_constraints": {
            "tenant_id": "tenant-1",
            "allowed_actions": ["execute_build"],
        },
    }
    authorize_expired = _build_authenticated_workflow_authorizer(
        db=FakeDatabase(expired), config=config, worker_token="kny_test_secret",
        connection_factory=FakeScopeConnection,
    )
    assert authorize_expired("token-1", "execute_build", "tenant-1", "workspace-1") is False



def test_postgres_event_store_verifies_chains_longer_than_one_page():
    connection = FakeEventConnection()
    store = PostgresEngineeringEventStore(lambda: connection)
    previous_hash = None
    for sequence in range(1, 1002):
        event = store.append(
            task_id="long-task", tenant_id="tenant-1", workspace_id="workspace-1",
            event_type="worker.progress", actor_id="worker-1",
            payload={"step": sequence},
            expected_previous_hash=previous_hash,
        )
        previous_hash = event["event_hash"]

    assert store.verify_chain(
        task_id="long-task", tenant_id="tenant-1", workspace_id="workspace-1"
    )
    # Corrupt an event beyond the first page; verification must inspect it.
    corrupted = list(connection.events[750])
    corrupted[10] = "tampered"
    connection.events[750] = tuple(corrupted)
    assert store.verify_chain(
        task_id="long-task", tenant_id="tenant-1", workspace_id="workspace-1"
    ) is False



def test_worker_host_requires_git_checkout_and_managed_root_on_real_mount(tmp_path):
    mount_root = tmp_path / "persistent"
    source = mount_root / "repositories" / "calculator"
    managed = mount_root / "workspaces"
    source.mkdir(parents=True)
    managed.mkdir(parents=True)
    subprocess = __import__("subprocess")
    subprocess.run(["git", "init", "-q", str(source)], check=True)
    (source / "app.py").write_text("print('base')\\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(source), "add", "app.py"], check=True)
    subprocess.run(
        ["git", "-C", str(source), "-c", "user.name=KDO Test",
         "-c", "user.email=kdo-test@example.invalid", "commit", "-qm", "base"],
        check=True,
    )
    mounts = tmp_path / "mounts"
    mounts.write_text(f"/dev/test {mount_root} ext4 rw,relatime 0 0\\n", encoding="utf-8")
    env = {
        "KDO_ENGINEERING_PERSISTENT_WORKSPACE_ROOT": str(mount_root),
        "KDO_ENGINEERING_SOURCE_REPOSITORY_PATH": str(source),
        "KDO_ENGINEERING_MANAGED_WORKSPACE_ROOT": str(managed),
    }

    actual_mount, actual_source, actual_managed = _require_persistent_workspace_paths(
        env, mounts_file=mounts
    )

    assert actual_mount == mount_root.resolve()
    assert actual_source == source.resolve()
    assert actual_managed == managed.resolve()


def test_worker_host_rejects_unmounted_ephemeral_workspace_paths(tmp_path):
    mount_root = tmp_path / "ephemeral"
    source = mount_root / "repo"
    managed = mount_root / "workspaces"
    source.mkdir(parents=True)
    managed.mkdir()
    mounts = tmp_path / "mounts"
    mounts.write_text("/dev/root / ext4 rw 0 0\\n", encoding="utf-8")

    with pytest.raises(StagingWorkerHostConfigurationError, match="persistent_workspace_mount_required"):
        _require_persistent_workspace_paths(
            {
                "KDO_ENGINEERING_PERSISTENT_WORKSPACE_ROOT": str(mount_root),
                "KDO_ENGINEERING_SOURCE_REPOSITORY_PATH": str(source),
                "KDO_ENGINEERING_MANAGED_WORKSPACE_ROOT": str(managed),
            },
            mounts_file=mounts,
        )


def test_worker_host_rejects_repository_or_workspace_outside_persistent_mount(tmp_path):
    mount_root = tmp_path / "persistent"
    source = mount_root / "repo"
    managed = tmp_path / "ephemeral-workspaces"
    mount_root.mkdir()
    source.mkdir()
    managed.mkdir()
    mounts = tmp_path / "mounts"
    mounts.write_text(f"/dev/test {mount_root} ext4 rw 0 0\\n", encoding="utf-8")

    with pytest.raises(
        StagingWorkerHostConfigurationError,
        match="managed_workspace_must_be_inside_persistent_mount",
    ):
        _require_persistent_workspace_paths(
            {
                "KDO_ENGINEERING_PERSISTENT_WORKSPACE_ROOT": str(mount_root),
                "KDO_ENGINEERING_SOURCE_REPOSITORY_PATH": str(source),
                "KDO_ENGINEERING_MANAGED_WORKSPACE_ROOT": str(managed),
            },
            mounts_file=mounts,
        )



def test_ephemeral_task_workspace_roots_are_separate_private_tmp_directories(tmp_path):
    source_root, managed_root = _require_ephemeral_task_workspace_roots({
        "KDO_ENGINEERING_EPHEMERAL_WORKSPACE_ROOT": str(tmp_path / "kdo-engineering"),
    })
    assert source_root != managed_root
    assert source_root.parent == managed_root.parent
    assert source_root.is_dir() and managed_root.is_dir()
    assert source_root.stat().st_mode & 0o777 == 0o700
    assert managed_root.stat().st_mode & 0o777 == 0o700


def test_ephemeral_task_workspace_root_rejects_paths_outside_tmp(tmp_path):
    with pytest.raises(StagingWorkerHostConfigurationError, match="must_be_under_tmp"):
        _require_ephemeral_task_workspace_roots({
            "KDO_ENGINEERING_EPHEMERAL_WORKSPACE_ROOT": str(tmp_path / "nested" / ".." / "escape"),
        })


def test_ephemeral_task_workspace_root_rejects_symlinked_components(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "linked"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(StagingWorkerHostConfigurationError, match="symlink_forbidden"):
        _require_ephemeral_task_workspace_roots({
            "KDO_ENGINEERING_EPHEMERAL_WORKSPACE_ROOT": str(link / "engineering"),
        })


def test_github_repository_adapter_requires_exact_worker_workspace_scope():
    with pytest.raises(StagingWorkerHostConfigurationError, match="github_connector_workspace_scope_mismatch"):
        _build_repository_artifact_adapters(
            config=_worker_config(),
            environ={"DEFAULT_WORKSPACE_ID": "different-workspace", "GITHUB_TOKEN": "placeholder"},
            connection_factory=lambda: None,
            storage_client=object(),
            source_root="/tmp/kdo-test-sources",
            managed_root="/tmp/kdo-test-workspaces",
        )
