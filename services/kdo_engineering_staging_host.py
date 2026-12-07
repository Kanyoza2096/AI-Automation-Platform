"""Staging-only trusted composition root for the KDO Engineering worker.

The worker uses the existing KDO Supabase service-client singleton, canonical
LLM Gateway, durable Action Kernel, scoped workspace API token, PostgreSQL queue,
and Phase 16.9 event ledger. This module never enables or starts the worker.
"""
from __future__ import annotations

import hashlib
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse

from services.kdo_engineering_worker_bootstrap import ProductionWorkerConfig
from services.kdo_engineering_workspaces import EngineeringWorkspaceError, validate_task_repository


class StagingWorkerHostConfigurationError(RuntimeError):
    """Raised when the staging worker cannot be safely composed."""


def _required(env: Mapping[str, str], name: str) -> str:
    value = str(env.get(name, "") or "").strip()
    if not value:
        raise StagingWorkerHostConfigurationError("required_worker_setting_missing:" + name)
    return value


def _bounded_int_setting(
    env: Mapping[str, str],
    name: str,
    *,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    raw = str(env.get(name, str(default))).strip()
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise StagingWorkerHostConfigurationError("invalid_worker_setting:" + name) from exc
    if not minimum <= value <= maximum:
        raise StagingWorkerHostConfigurationError("worker_setting_out_of_range:" + name)
    return value


def _decode_mount_path(value: str) -> str:
    return (
        value.replace("\\040", " ")
        .replace("\\011", "\t")
        .replace("\\012", "\n")
        .replace("\\134", "\\")
    )


def _require_persistent_workspace_paths(
    env: Mapping[str, str],
    *,
    mounts_file: str | Path = "/proc/self/mounts",
) -> tuple[Path, Path, Path]:
    """Require source checkout and managed worktrees to live on a real mounted disk.

    Render's container filesystem is ephemeral across deploys/restarts. This
    check requires an explicit mountpoint in the current process mount table and
    confines both repository and worktree directories beneath that mount. It
    performs no directory creation or writes.
    """
    mount_root = Path(_required(env, "KDO_ENGINEERING_PERSISTENT_WORKSPACE_ROOT")).resolve()
    source_path = Path(_required(env, "KDO_ENGINEERING_SOURCE_REPOSITORY_PATH")).resolve()
    managed_root = Path(_required(env, "KDO_ENGINEERING_MANAGED_WORKSPACE_ROOT")).resolve()
    try:
        mount_lines = Path(mounts_file).read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise StagingWorkerHostConfigurationError("persistent_workspace_mount_table_unavailable") from exc

    mounted_paths = set()
    for line in mount_lines:
        fields = line.split()
        if len(fields) >= 2:
            mounted_paths.add(Path(_decode_mount_path(fields[1])).resolve())

    if mount_root not in mounted_paths or not mount_root.is_dir():
        raise StagingWorkerHostConfigurationError("persistent_workspace_mount_required")
    for name, candidate in (
        ("source_repository", source_path),
        ("managed_workspace", managed_root),
    ):
        if candidate == mount_root or not candidate.is_relative_to(mount_root):
            raise StagingWorkerHostConfigurationError(name + "_must_be_inside_persistent_mount")
    if (
        source_path == managed_root
        or source_path in managed_root.parents
        or managed_root in source_path.parents
    ):
        raise StagingWorkerHostConfigurationError("source_and_managed_workspace_roots_must_be_disjoint")
    if not source_path.is_dir():
        raise StagingWorkerHostConfigurationError("engineering_source_repository_path_missing")
    try:
        source_path = validate_task_repository(
            source_path, repository_ref=None, base_ref="HEAD"
        )
    except EngineeringWorkspaceError as exc:
        raise StagingWorkerHostConfigurationError(
            "engineering_source_repository_git_checkout_required"
        ) from exc
    return mount_root, source_path, managed_root


def _build_daytona_remote_test_provider(
    *,
    config: ProductionWorkerConfig,
    environ: Mapping[str, str],
):
    """Construct Daytona only for an explicitly selected remote patch-and-test deployment."""
    if config.test_execution_mode != "remote":
        return None
    if config.remote_tests_enabled is not True:
        raise StagingWorkerHostConfigurationError("remote_test_execution_requires_explicit_opt_in")

    try:
        from services.kdo_engineering_daytona_test_provider import DaytonaRemoteTestProvider

        provider = DaytonaRemoteTestProvider(
            api_key=_required(environ, "KDO_ENGINEERING_DAYTONA_API_KEY"),
            image_name=_required(environ, "KDO_ENGINEERING_DAYTONA_WORKER_IMAGE"),
            expected_sdk_version=_required(environ, "KDO_ENGINEERING_DAYTONA_SDK_VERSION"),
            cpu_cores=_bounded_int_setting(
                environ, "KDO_ENGINEERING_DAYTONA_CPU_CORES",
                default=1, minimum=1, maximum=4,
            ),
            memory_gib=_bounded_int_setting(
                environ, "KDO_ENGINEERING_DAYTONA_MEMORY_GIB",
                default=2, minimum=1, maximum=8,
            ),
            disk_gib=_bounded_int_setting(
                environ, "KDO_ENGINEERING_DAYTONA_DISK_GIB",
                default=5, minimum=2, maximum=10,
            ),
            target=environ.get("KDO_ENGINEERING_DAYTONA_TARGET"),
        )
        provider.validate_runtime_dependency()
        return provider
    except StagingWorkerHostConfigurationError:
        raise
    except Exception as exc:
        raise StagingWorkerHostConfigurationError(
            "daytona_remote_workspace_provider_configuration_invalid"
        ) from exc


def _require_ephemeral_task_workspace_roots(
    env: Mapping[str, str],
) -> tuple[Path, Path]:
    """Create isolated per-process source/worktree roots beneath ephemeral /tmp.

    Durable state is stored in Supabase Storage + Postgres. These paths are only
    disposable working copies and can be lost safely between deploys.
    """
    raw = str(env.get("KDO_ENGINEERING_EPHEMERAL_WORKSPACE_ROOT", "/tmp/kdo-engineering") or "").strip()
    candidate = Path(raw)
    if not candidate.is_absolute() or any(part in {"", ".", ".."} for part in candidate.parts[1:]):
        raise StagingWorkerHostConfigurationError("ephemeral_workspace_root_must_be_absolute_and_normalized")
    tmp_root = Path("/tmp").resolve()
    raw_absolute = Path(os.path.abspath(candidate))
    if raw_absolute == tmp_root or not raw_absolute.is_relative_to(tmp_root):
        raise StagingWorkerHostConfigurationError("ephemeral_workspace_root_must_be_under_tmp")
    cursor = tmp_root
    for part in raw_absolute.relative_to(tmp_root).parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise StagingWorkerHostConfigurationError("ephemeral_workspace_symlink_forbidden")
    resolved = raw_absolute.resolve(strict=False)
    if resolved == tmp_root or not resolved.is_relative_to(tmp_root):
        raise StagingWorkerHostConfigurationError("ephemeral_workspace_root_must_be_under_tmp")
    try:
        resolved.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(resolved, 0o700)
        source_root = resolved / "sources"
        managed_root = resolved / "workspaces"
        for path in (source_root, managed_root):
            if path.is_symlink():
                raise StagingWorkerHostConfigurationError("ephemeral_workspace_symlink_forbidden")
            path.mkdir(mode=0o700, exist_ok=True)
            os.chmod(path, 0o700)
            if not path.is_dir():
                raise StagingWorkerHostConfigurationError("ephemeral_workspace_directory_required")
    except StagingWorkerHostConfigurationError:
        raise
    except OSError as exc:
        raise StagingWorkerHostConfigurationError("ephemeral_workspace_root_unavailable") from exc
    source_root = source_root.resolve()
    managed_root = managed_root.resolve()
    if (
        source_root == managed_root
        or source_root in managed_root.parents
        or managed_root in source_root.parents
        or not source_root.is_relative_to(tmp_root)
        or not managed_root.is_relative_to(tmp_root)
    ):
        raise StagingWorkerHostConfigurationError("ephemeral_workspace_roots_invalid")
    return source_root, managed_root


def _build_repository_artifact_adapters(
    *,
    config: ProductionWorkerConfig,
    environ: Mapping[str, str],
    connection_factory: Any,
    storage_client: Any,
    source_root: str | Path,
    managed_root: str | Path,
):
    """Build task-scoped GitHub source and private Supabase artifact adapters."""
    github_workspace = (
        str(environ.get("KDO_ENGINEERING_GITHUB_WORKSPACE_ID", "") or "").strip()
        or str(environ.get("DEFAULT_WORKSPACE_ID", "") or "").strip()
    )
    if not github_workspace or github_workspace != config.workspace_id:
        raise StagingWorkerHostConfigurationError("github_connector_workspace_scope_mismatch")
    # Match the Engineering Console's single-workspace connection exactly;
    # source hydration and repository binding must use the same GitHub identity.
    github_token = str(environ.get("GITHUB_ACCESS_TOKEN", "") or "").strip()
    if not github_token:
        raise StagingWorkerHostConfigurationError("engineering_github_connector_token_required")
    try:
        from services.connectors.github_adapter import GitHubAdapter
        from services.kdo_engineering_repository_source import GitHubRepositorySource
        from services.kdo_engineering_supabase_artifacts import SupabaseEngineeringArtifactRepository
        from services.kdo_engineering_workspace_artifact_lifecycle import EngineeringWorkspaceArtifactLifecycle

        github_adapter = GitHubAdapter(
            token=github_token,
            allow_mutations=False,
            allow_high_risk=False,
        )
        repository_source = GitHubRepositorySource(github=github_adapter)
        artifact_repository = SupabaseEngineeringArtifactRepository(
            connection_factory=connection_factory,
            storage_client=storage_client,
        )
        artifact_lifecycle = EngineeringWorkspaceArtifactLifecycle(
            artifact_repository=artifact_repository,
            source_root=source_root,
            managed_root=managed_root,
        )
    except Exception as exc:
        raise StagingWorkerHostConfigurationError("repository_artifact_adapters_unavailable") from exc
    return repository_source, artifact_lifecycle


def _project_ref_from_settings(
    settings: Any,
    config: ProductionWorkerConfig,
    env: Mapping[str, str],
    *,
    expected_environment: str = "staging",
) -> str:
    expected = _required(env, "KDO_ENGINEERING_EXPECTED_SUPABASE_PROJECT_REF")
    actual_environment = (getattr(settings, "environment", "") or "").strip().lower()
    allowed_environments = {"staging", "test"} if expected_environment == "staging" else {"production"}
    if actual_environment not in allowed_environments:
        reason = "worker_environment_must_be_staging" if expected_environment == "staging" else "worker_environment_must_be_production"
        raise StagingWorkerHostConfigurationError(reason)
    supabase_host = urlparse(str(getattr(settings, "supabase_url", "") or "")).hostname
    if supabase_host != f"{expected}.supabase.co":
        raise StagingWorkerHostConfigurationError("supabase_url_does_not_match_expected_project")

    database_url = urlparse(config.database_url)
    host = (database_url.hostname or "").lower()
    username = database_url.username or ""
    if host == f"db.{expected}.supabase.co":
        valid_database_identity = username == "postgres"
    elif host.endswith(".pooler.supabase.com"):
        valid_database_identity = username == f"postgres.{expected}"
    else:
        valid_database_identity = False
    if not valid_database_identity:
        raise StagingWorkerHostConfigurationError("postgres_dsn_does_not_match_expected_project")
    return expected


def _one_row(response: Any) -> dict[str, Any] | None:
    data = getattr(response, "data", None)
    if isinstance(data, Mapping):
        return dict(data)
    if isinstance(data, list) and len(data) == 1 and isinstance(data[0], Mapping):
        return dict(data[0])
    return None


def _build_authenticated_workflow_authorizer(
    *,
    db: Any,
    config: ProductionWorkerConfig,
    worker_token: str,
    connection_factory: Any,
):
    token_hash = hashlib.sha256(worker_token.encode("utf-8")).hexdigest()
    allowed_actions = frozenset({"execute_build"})

    def authorize(actor_id: str, action: str, tenant_id: str, workspace_id: str) -> bool:
        if not (
            actor_id == config.actor_id
            and tenant_id == config.tenant_id
            and workspace_id == config.workspace_id
            and action in allowed_actions
        ):
            return False
        try:
            token_response = (
                db.table("api_tokens")
                .select("id,workspace_id,name,permissions,expires_at,revoked,credential_purpose,resource_constraints")
                .eq("token_hash", token_hash)
                .eq("revoked", False)
                .maybe_single()
                .execute()
            )
            token = _one_row(token_response)
            if not token or token.get("id") != config.actor_id:
                return False
            if token.get("workspace_id") != config.workspace_id or token.get("revoked") is not False:
                return False
            if token.get("name") != "kdo-engineering-worker":
                return False
            if token.get("credential_purpose") != "engineering_worker":
                return False
            expected_constraints = {
                "tenant_id": config.tenant_id,
                "allowed_actions": ["execute_build"],
            }
            if token.get("resource_constraints") != expected_constraints:
                return False
            permissions = {str(item).strip().lower() for item in (token.get("permissions") or [])}
            if permissions != {"write"}:
                return False
            expiry = token.get("expires_at")
            if not expiry:
                return False
            try:
                parsed_expiry = datetime.fromisoformat(str(expiry).replace("Z", "+00:00"))
                if parsed_expiry.tzinfo is None or datetime.now(timezone.utc) >= parsed_expiry:
                    return False
            except (TypeError, ValueError):
                return False

            workspace_response = (
                db.table("workspaces")
                .select("id,status")
                .eq("id", config.workspace_id)
                .maybe_single()
                .execute()
            )
            workspace = _one_row(workspace_response)
            if not workspace or workspace.get("status") != "active":
                return False

            connection = cursor = None
            try:
                connection = connection_factory()
                cursor = connection.cursor()
                cursor.execute(
                    """SELECT EXISTS(
                         SELECT 1 FROM public.kdo_engineering_tasks
                         WHERE tenant_id=%s AND workspace_id=%s
                       )""",
                    (tenant_id, workspace_id),
                )
                row = cursor.fetchone()
                return bool(row and row[0] is True)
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
        except Exception:
            return False

    return authorize


def _build_host_arguments(
    *,
    config: ProductionWorkerConfig,
    connection_factory: Any,
    environ: Mapping[str, str] | None = None,
    expected_environment: str = "staging",
    expected_project_ref: str | None = None,
) -> dict[str, Any]:
    """Build trusted dependencies only after an exact environment/project check."""
    env = os.environ if environ is None else environ
    from config.settings import settings

    project_ref = _project_ref_from_settings(
        settings, config, env, expected_environment=expected_environment,
    )
    if expected_project_ref is not None and project_ref != expected_project_ref:
        raise StagingWorkerHostConfigurationError("worker_project_ref_not_allowlisted")
    worker_token = _required(env, "KDO_ENGINEERING_WORKER_API_TOKEN")
    if not worker_token.startswith("kny_"):
        raise StagingWorkerHostConfigurationError("dedicated_engineering_worker_token_required")

    from services.supabase import get_service_client_from_settings
    db = get_service_client_from_settings()
    if db is None or not callable(getattr(db, "table", None)):
        raise StagingWorkerHostConfigurationError("canonical_supabase_service_client_required")

    token_hash = hashlib.sha256(worker_token.encode("utf-8")).hexdigest()
    token = _one_row(
        db.table("api_tokens")
        .select("id,workspace_id,name,permissions,expires_at,revoked,credential_purpose,resource_constraints")
        .eq("token_hash", token_hash)
        .eq("revoked", False)
        .maybe_single()
        .execute()
    )
    if not token or token.get("id") != config.actor_id:
        raise StagingWorkerHostConfigurationError("worker_actor_must_match_persisted_api_token_id")
    if token.get("workspace_id") != config.workspace_id:
        raise StagingWorkerHostConfigurationError("worker_token_workspace_mismatch")
    if token.get("name") != "kdo-engineering-worker":
        raise StagingWorkerHostConfigurationError("dedicated_engineering_worker_token_name_required")
    if token.get("credential_purpose") != "engineering_worker":
        raise StagingWorkerHostConfigurationError("dedicated_engineering_worker_credential_purpose_required")
    expected_constraints = {
        "tenant_id": config.tenant_id,
        "allowed_actions": ["execute_build"],
    }
    if token.get("resource_constraints") != expected_constraints:
        raise StagingWorkerHostConfigurationError("engineering_worker_token_scope_mismatch")
    permissions = {str(item).strip().lower() for item in (token.get("permissions") or [])}
    if permissions != {"write"}:
        raise StagingWorkerHostConfigurationError("engineering_worker_token_must_be_write_only")
    expiry = token.get("expires_at")
    if not expiry:
        raise StagingWorkerHostConfigurationError("engineering_worker_token_expiry_required")
    try:
        parsed_expiry = datetime.fromisoformat(str(expiry).replace("Z", "+00:00"))
        if parsed_expiry.tzinfo is None:
            raise ValueError("timezone_required")
        if datetime.now(timezone.utc) >= parsed_expiry:
            raise StagingWorkerHostConfigurationError("worker_token_expired")
    except (TypeError, ValueError) as exc:
        raise StagingWorkerHostConfigurationError("engineering_worker_token_expiry_invalid") from exc
    workspace = _one_row(
        db.table("workspaces")
        .select("id,status")
        .eq("id", config.workspace_id)
        .maybe_single()
        .execute()
    )
    if not workspace or workspace.get("status") != "active":
        raise StagingWorkerHostConfigurationError("worker_workspace_not_active")

    from services.action_kernel import build_default_action_kernel
    action_kernel = build_default_action_kernel(db=db, allow_in_memory=False)
    if getattr(action_kernel, "db", None) is not db or getattr(action_kernel, "allow_in_memory", False):
        raise StagingWorkerHostConfigurationError("canonical_durable_action_kernel_required")

    from ai.gateway import get_llm_gateway
    gateway = get_llm_gateway()
    if gateway is None or not callable(getattr(gateway, "complete_structured", None)):
        raise StagingWorkerHostConfigurationError("canonical_kdo_llm_gateway_required")

    from services.kdo_engineering_postgres_event_store import PostgresEngineeringEventStore
    event_store = PostgresEngineeringEventStore(connection_factory)

    capabilities_raw = _required(env, "KDO_ENGINEERING_WORKER_REPAIR_CAPABILITIES")
    repair_capabilities = frozenset(
        value.strip() for value in capabilities_raw.split(",") if value.strip()
    )
    allowed_capabilities = {
        "backend", "api", "services", "frontend", "ui", "accessibility",
        "database", "schema", "migrations", "integration", "refactoring",
        "maintainability",
    }
    if not repair_capabilities or not repair_capabilities.issubset(allowed_capabilities):
        raise StagingWorkerHostConfigurationError("worker_repair_capabilities_not_allowlisted")

    def repair_capabilities_factory(_task: Any, _steps: tuple[str, ...]):
        return repair_capabilities

    source_path, managed_root = _require_ephemeral_task_workspace_roots(env)
    repository_source, artifact_lifecycle = _build_repository_artifact_adapters(
        config=config,
        environ=env,
        connection_factory=connection_factory,
        storage_client=db,
        source_root=source_path,
        managed_root=managed_root,
    )
    image_setting = (
        "KDO_ENGINEERING_DAYTONA_WORKER_IMAGE"
        if config.test_execution_mode == "remote"
        else "KDO_ENGINEERING_WORKER_IMAGE"
    )
    image = _required(env, image_setting)
    if "@sha256:" not in image:
        raise StagingWorkerHostConfigurationError("digest_pinned_worker_image_required")

    remote_test_provider = _build_daytona_remote_test_provider(config=config, environ=env)

    authorizer = _build_authenticated_workflow_authorizer(
        db=db, config=config, worker_token=worker_token,
        connection_factory=connection_factory,
    )
    return {
        "source_repository_path": source_path,
        "managed_workspace_root": managed_root,
        "pinned_worker_image": image,
        "gateway": gateway,
        "action_kernel": action_kernel,
        "authenticated_workflow_authorizer": authorizer,
        "repair_capabilities_factory": repair_capabilities_factory,
        "event_store": event_store,
        "remote_test_provider": remote_test_provider,
        "repository_source": repository_source,
        "artifact_lifecycle": artifact_lifecycle,
        "docker_binary": env.get("KDO_ENGINEERING_DOCKER_BINARY", "docker").strip() or "docker",
        "test_profile": env.get("KDO_ENGINEERING_TEST_PROFILE", "pytest").strip() or "pytest",
        "test_timeout_seconds": _bounded_int_setting(
            env, "KDO_ENGINEERING_TEST_TIMEOUT_SECONDS", default=120, minimum=10, maximum=900,
        ),
        "max_repair_attempts": _bounded_int_setting(
            env, "KDO_ENGINEERING_MAX_REPAIR_ATTEMPTS", default=1, minimum=0, maximum=5,
        ),
        "memory_limit": env.get("KDO_ENGINEERING_DOCKER_MEMORY_LIMIT", "1g").strip() or "1g",
        "cpu_limit": env.get("KDO_ENGINEERING_DOCKER_CPU_LIMIT", "1.0").strip() or "1.0",
        "pids_limit": _bounded_int_setting(
            env, "KDO_ENGINEERING_DOCKER_PIDS_LIMIT", default=128, minimum=16, maximum=1024,
        ),
    }


def build_host_arguments(
    *,
    config: ProductionWorkerConfig,
    connection_factory: Any,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Staging-only public entrypoint; production has a separate guarded module."""
    return _build_host_arguments(
        config=config, connection_factory=connection_factory,
        environ=environ, expected_environment="staging",
    )
