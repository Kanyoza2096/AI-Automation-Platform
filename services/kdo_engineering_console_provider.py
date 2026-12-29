"""Explicit PostgreSQL provider for the KDO engineering console.

This provider persists task intake, plan submissions and review decisions. It does
not pretend that dynamic agent planning or sandbox execution is available: those
capabilities remain false until a real worker/orchestrator is injected separately.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from services.kdo_engineering_postgres_repositories import PostgresEngineeringTaskRepository
from services.kdo_engineering_task_messages import (
    DELIVERY_DISPATCHED,
    DELIVERY_DISPATCH_FAILED,
    EngineeringFollowUpRejected,
    PostgresEngineeringTaskMessageRepository,
    normalize_follow_up,
)
from services.kdo_engineering_task_repository import EngineeringTaskConflict, EngineeringTaskNotFound
from services.kdo_engineering_vertical_contracts import (
    TERMINAL_STATUSES,
    EngineeringTaskContract,
    EngineeringTaskStatus,
)


logger = logging.getLogger(__name__)


class EngineeringConsoleProviderError(RuntimeError):
    pass


def _active_agents_for_job(job: dict[str, Any] | None, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """Project only a currently leased worker as active; stale leases are not activity."""
    if not job or job.get("status") != "running" or not job.get("lease_owner"):
        return []
    expiry = job.get("lease_expires_at")
    if isinstance(expiry, str):
        try:
            expiry = datetime.fromisoformat(expiry.replace("Z", "+00:00"))
        except ValueError:
            return []
    if not isinstance(expiry, datetime):
        return []
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    if expiry <= current:
        return []
    return [{
        "agent_id": str(job["lease_owner"]),
        "name": str(job["lease_owner"]),
        "role": "Build Worker",
        "status": "running",
        "activity": "Executing a lease-held engineering build job",
        "job_id": job.get("job_id"),
        "lease_expires_at": expiry.isoformat(),
    }]


def _verified_task_repository_binding(task: EngineeringTaskContract) -> dict[str, Any]:
    """Fail closed unless the task has a verified GitHub repo + exact base commit."""
    import re

    match = re.fullmatch(
        r"https://github\.com/([A-Za-z0-9][A-Za-z0-9._-]{0,99})/([A-Za-z0-9][A-Za-z0-9._-]{0,99})\.git",
        task.repository_ref or "",
    )
    raw_binding = (task.metadata or {}).get("repository_binding")
    if not isinstance(raw_binding, dict):
        raise EngineeringConsoleProviderError("verified_github_repository_binding_required")
    binding = dict(raw_binding)
    repository_id = binding.get("repository_id")
    if (
        match is None
        or not isinstance(task.base_revision, str)
        or not re.fullmatch(r"[0-9a-f]{40,64}", task.base_revision)
        or binding.get("provider") != "github"
        or not isinstance(binding.get("repository_full_name"), str)
        or binding["repository_full_name"].lower() != f"{match.group(1)}/{match.group(2)}".lower()
        or isinstance(repository_id, bool)
        or not isinstance(repository_id, int)
        or repository_id <= 0
        or binding.get("commit_sha") != task.base_revision
        or not isinstance(binding.get("requested_ref"), str)
        or not binding["requested_ref"].strip()
        or not isinstance(binding.get("bound_by"), str)
        or not binding["bound_by"].strip()
    ):
        raise EngineeringConsoleProviderError("verified_github_repository_binding_required")
    return binding


def _task_payload(task: EngineeringTaskContract, *, build_job: dict[str, Any] | None = None) -> dict[str, Any]:
    evidence = dict(task.evidence or {})
    return {
        "task_id": task.task_id,
        "tenant_id": task.tenant_id,
        "workspace_id": task.workspace_id,
        "objective": task.objective,
        "acceptance_criteria": list(task.acceptance_criteria),
        "idempotency_key": task.idempotency_key,
        "status": task.status.value,
        "revision": task.revision,
        "repository_ref": task.repository_ref,
        "base_revision": task.base_revision,
        "metadata": dict(task.metadata or {}),
        "evidence": evidence,
        "approval_required": task.status == EngineeringTaskStatus.PROPOSED and evidence.get("plan_review", {}).get("state") == "submitted",
        "build_job": build_job,
        "active_agents": _active_agents_for_job(build_job),
        "created_at": None,
        "updated_at": None,
    }


class PostgresEngineeringConsoleProvider:
    """Workspace-scoped console provider using the Phase 16.5 PostgreSQL task store."""

    def __init__(
        self,
        connection_factory: Callable[[], Any],
        *,
        plan_generator: Callable[..., dict[str, Any]] | None = None,
        build_admission: Any = None,
        build_admission_error: str | None = None,
        github_adapter: Any = None,
        github_workspace_id: str | None = None,
        github_repository_creation_enabled: bool = False,
        github_repository_creation_kernel: Any = None,
        workspace_recovery: Any = None,
        follow_up_dispatcher: Any = None,
    ):
        if not callable(connection_factory):
            raise ValueError("postgres_connection_factory_required")
        self._connect = connection_factory
        self.tasks = PostgresEngineeringTaskRepository(connection_factory)
        self.messages = PostgresEngineeringTaskMessageRepository(connection_factory)
        # Optional real consumer for operator follow-ups. It must expose a
        # ``dispatch`` callable; otherwise follow-ups stay durably recorded and
        # are truthfully reported as awaiting a consumer.
        self._follow_up_dispatcher = (
            follow_up_dispatcher
            if callable(getattr(follow_up_dispatcher, "dispatch", None))
            else None
        )
        self._plan_generator = plan_generator if callable(plan_generator) else None
        self._build_admission = build_admission
        self._build_admission_error = build_admission_error
        self._github = github_adapter
        self._github_workspace_id = (
            github_workspace_id.strip()
            if isinstance(github_workspace_id, str) and github_workspace_id.strip()
            else None
        )
        self._github_repository_creation_enabled = github_repository_creation_enabled is True
        self._github_repository_creation_kernel = (
            github_repository_creation_kernel
            if callable(getattr(github_repository_creation_kernel, "execute", None))
            else None
        )
        self._workspace_recovery = (
            workspace_recovery
            if callable(getattr(workspace_recovery, "reconcile", None))
            else None
        )
        # Optional OpenHands Cloud dispatch facade. ``None`` means the feature is
        # disabled (or unconfigured); nothing is constructed at boot in that case.
        self.openhands = None

    def _require_github_scope(self, workspace_id: str, *, require_creation: bool = False) -> Any:
        if not isinstance(workspace_id, str) or not workspace_id.strip():
            raise EngineeringConsoleProviderError("github_workspace_scope_required")
        if self._github is None or self._github_workspace_id is None:
            raise EngineeringConsoleProviderError("github_repository_connection_unavailable")
        if workspace_id != self._github_workspace_id:
            raise EngineeringConsoleProviderError("github_repository_workspace_scope_rejected")
        if require_creation and not self._github_repository_creation_enabled:
            raise EngineeringConsoleProviderError("github_repository_creation_disabled")
        return self._github

    def list_repositories(
        self, *, workspace_id: str, per_page: int = 50, page: int = 1,
    ) -> dict[str, Any]:
        github = self._require_github_scope(workspace_id)
        if (
            isinstance(per_page, bool) or not isinstance(per_page, int)
            or not 1 <= per_page <= 100
            or isinstance(page, bool) or not isinstance(page, int) or page < 1
        ):
            raise EngineeringConsoleProviderError("github_repository_pagination_invalid")
        try:
            rows = github.list_repos(
                visibility="all",
                affiliation="owner,collaborator,organization_member",
                per_page=per_page,
                page=page,
                sort="updated",
                direction="desc",
            )
        except Exception as exc:
            raise EngineeringConsoleProviderError("github_repository_inventory_unavailable") from exc
        if not isinstance(rows, list):
            raise EngineeringConsoleProviderError("github_repository_inventory_response_invalid")
        repositories = []
        for item in rows:
            if not isinstance(item, dict):
                continue
            full_name = item.get("full_name")
            repository_id = item.get("id")
            default_branch = item.get("default_branch")
            if (
                not isinstance(full_name, str)
                or "/" not in full_name
                or isinstance(repository_id, bool)
                or not isinstance(repository_id, int)
                or repository_id <= 0
                or not isinstance(default_branch, str)
                or not default_branch.strip()
            ):
                continue
            repositories.append({
                "id": repository_id,
                "full_name": full_name,
                "name": item.get("name") if isinstance(item.get("name"), str) else full_name.split("/", 1)[1],
                "private": item.get("private") is True,
                "default_branch": default_branch,
                "archived": item.get("archived") is True,
                "disabled": item.get("disabled") is True,
                "html_url": item.get("html_url") if isinstance(item.get("html_url"), str) else None,
                "description": item.get("description") if isinstance(item.get("description"), str) else None,
            })
        return {"repositories": repositories, "page": page, "per_page": per_page}

    def bind_repository(
        self,
        *,
        task_id: str,
        workspace_id: str,
        user_id: str,
        repository_full_name: str,
        base_ref: str | None,
        expected_revision: int,
    ) -> dict[str, Any]:
        github = self._require_github_scope(workspace_id)
        if not isinstance(user_id, str) or not user_id.strip() or user_id == "authenticated_user":
            raise EngineeringConsoleProviderError("trusted_operator_identity_required")
        if (
            not isinstance(repository_full_name, str)
            or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}/[A-Za-z0-9][A-Za-z0-9._-]{0,99}",
                repository_full_name,
            )
        ):
            raise EngineeringConsoleProviderError("github_repository_full_name_invalid")
        if base_ref is not None and (
            not isinstance(base_ref, str) or not base_ref.strip() or len(base_ref) > 255
        ):
            raise EngineeringConsoleProviderError("github_repository_base_ref_invalid")
        if (
            isinstance(expected_revision, bool)
            or not isinstance(expected_revision, int)
            or expected_revision < 1
        ):
            raise EngineeringConsoleProviderError("expected_revision_required")
        try:
            from services.kdo_engineering_workspaces import canonical_github_repository_ref
            from services.kdo_engineering_phase16_2 import Phase162Error
            try:
                task = self.tasks.get(
                    task_id, tenant_id=workspace_id, workspace_id=workspace_id,
                )
            except EngineeringTaskNotFound:
                raise
            if task.revision != expected_revision:
                raise EngineeringTaskConflict("stale_revision")
            if task.status != EngineeringTaskStatus.PROPOSED:
                raise EngineeringConsoleProviderError("repository_binding_requires_proposed_task")
            plan_review = dict((task.evidence or {}).get("plan_review", {}))
            if plan_review.get("state") in {"submitted", "approved", "rejected"}:
                raise EngineeringConsoleProviderError("repository_binding_must_precede_plan_submission")

            existing_binding = dict((task.metadata or {}).get("repository_binding", {}))
            if task.repository_ref is not None or task.base_revision is not None:
                same_repo = (
                    isinstance(existing_binding.get("repository_full_name"), str)
                    and existing_binding["repository_full_name"].lower()
                    == repository_full_name.lower()
                )
                same_ref = (
                    base_ref is None
                    or base_ref.strip() == existing_binding.get("requested_ref")
                )
                if same_repo and same_ref and task.repository_ref and task.base_revision:
                    _verified_task_repository_binding(task)
                    return _task_payload(task)
                raise EngineeringConsoleProviderError("repository_binding_already_exists")

            canonical = canonical_github_repository_ref(
                f"https://github.com/{repository_full_name}.git"
            )
            _, owner, repo = canonical.split("/", 2)
            metadata = github.get_repository(owner, repo)
            if not isinstance(metadata, dict):
                raise EngineeringConsoleProviderError("github_repository_metadata_invalid")
            full_name = metadata.get("full_name")
            repository_id = metadata.get("id")
            if (
                not isinstance(full_name, str)
                or full_name.lower() != repository_full_name.lower()
                or isinstance(repository_id, bool)
                or not isinstance(repository_id, int)
                or repository_id <= 0
                or metadata.get("archived") is True
                or metadata.get("disabled") is True
            ):
                raise EngineeringConsoleProviderError("github_repository_identity_or_state_invalid")
            resolved_ref = (
                base_ref.strip() if isinstance(base_ref, str) and base_ref.strip()
                else metadata.get("default_branch")
            )
            if not isinstance(resolved_ref, str) or not resolved_ref.strip():
                raise EngineeringConsoleProviderError("github_repository_default_branch_unavailable")
            resolved = github.resolve_commit(owner, repo, resolved_ref)
            if (
                not isinstance(resolved, dict)
                or resolved.get("repository", "").lower() != full_name.lower()
            ):
                raise EngineeringConsoleProviderError("github_repository_commit_resolution_mismatch")
            commit_sha = resolved.get("commit_sha")
            if not isinstance(commit_sha, str) or not __import__("re").fullmatch(r"[0-9a-f]{40,64}", commit_sha):
                raise EngineeringConsoleProviderError("github_repository_commit_sha_invalid")
            binding = {
                "provider": "github",
                "repository_id": repository_id,
                "repository_full_name": full_name,
                "private": metadata.get("private") is True,
                "default_branch": metadata.get("default_branch"),
                "requested_ref": resolved_ref,
                "commit_sha": commit_sha,
                "bound_by": user_id,
                "bound_at": datetime.now(timezone.utc).isoformat(),
            }
            updated = self.tasks.bind_repository(
                task_id,
                tenant_id=workspace_id,
                workspace_id=workspace_id,
                expected_revision=expected_revision,
                repository_ref=f"https://github.com/{full_name}.git",
                base_revision=commit_sha,
                binding_metadata=binding,
            )
            self._append_event(
                task_id=task_id,
                workspace_id=workspace_id,
                event_type="repository_bound",
                actor_id=user_id,
                payload={
                    "revision": updated.revision,
                    "repository": full_name,
                    "base_revision": commit_sha,
                    "requested_ref": resolved_ref,
                },
            )
            return _task_payload(updated)
        except (EngineeringTaskNotFound, EngineeringTaskConflict, Phase162Error):
            raise
        except EngineeringConsoleProviderError:
            raise
        except Exception as exc:
            raise EngineeringConsoleProviderError("github_repository_binding_unavailable") from exc

    async def create_repository(
        self,
        *,
        workspace_id: str,
        user_id: str,
        name: str,
        owner_type: str = "user",
        owner: str | None = None,
        private: bool = True,
        description: str = "",
        confirm: bool = False,
        decision_id: str | None = None,
    ) -> dict[str, Any]:
        github = self._require_github_scope(workspace_id, require_creation=True)
        if not isinstance(user_id, str) or not user_id.strip() or user_id == "authenticated_user":
            raise EngineeringConsoleProviderError("trusted_operator_identity_required")
        if confirm is not True:
            raise EngineeringConsoleProviderError("repository_creation_requires_explicit_confirmation")
        if self._github_repository_creation_kernel is None:
            raise EngineeringConsoleProviderError("repository_creation_action_kernel_unavailable")
        if not isinstance(decision_id, str) or not decision_id.strip() or len(decision_id) > 256:
            raise EngineeringConsoleProviderError("repository_creation_approved_decision_required")
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", name)
            or name in {".", ".."}
        ):
            raise EngineeringConsoleProviderError("repository_name_invalid")
        if owner_type not in {"user", "organization"}:
            raise EngineeringConsoleProviderError("repository_owner_type_invalid")
        if owner_type == "organization" and (
            not isinstance(owner, str) or not owner.strip()
        ):
            raise EngineeringConsoleProviderError("organization_owner_required")
        if owner_type == "user" and owner is not None:
            raise EngineeringConsoleProviderError("personal_repository_owner_is_authenticated_user")
        if not isinstance(private, bool) or not isinstance(description, str) or len(description) > 350:
            raise EngineeringConsoleProviderError("repository_creation_parameters_invalid")

        from services.sector_github_repository_creation_execution import (
            GITHUB_REPOSITORY_CREATE_ACTION,
        )
        try:
            result = await self._github_repository_creation_kernel.execute(
                workspace_id=workspace_id,
                action_type=GITHUB_REPOSITORY_CREATE_ACTION,
                parameters={
                    "name": name,
                    "owner_type": owner_type,
                    "owner": owner,
                    "private": private,
                    "description": description,
                    "confirm": True,
                    "decision_id": decision_id.strip(),
                },
                risk_level="high",
                decision_id=decision_id.strip(),
                idempotency_key=f"github-repository-create:{workspace_id}:{decision_id.strip()}",
                source="kdo_engineering_console",
                metadata={"actor_id": user_id, "workspace_id": workspace_id},
            )
        except Exception as exc:
            raise EngineeringConsoleProviderError("github_repository_creation_governed_action_failed") from exc
        if not isinstance(result, dict):
            raise EngineeringConsoleProviderError("github_repository_creation_action_result_invalid")
        status = str(result.get("status") or "").strip().lower()
        output = result.get("output") if isinstance(result.get("output"), dict) else {}
        if status in {"governance_required", "approval_required"}:
            return {
                "status": status,
                "error": "A valid approved KDO decision for github_repository_create is required",
                "bound_to_task": False,
                "reconciliation_required": False,
            }
        if status == "succeeded":
            metadata = output.get("repository") if isinstance(output.get("repository"), dict) else {}
            return {
                "status": "succeeded",
                "repository_id": output.get("provider_object_id"),
                "metadata": metadata,
                "request_id": output.get("request_id"),
                "bound_to_task": False,
                "action_execution_id": result.get("execution_id"),
                "action_intent_id": result.get("intent_id"),
            }
        if status == "uncertain":
            return {
                "status": "uncertain",
                "repository_id": None,
                "metadata": output.get("repository", {}),
                "request_id": output.get("request_id"),
                "bound_to_task": False,
                "reconciliation_required": True,
                "action_execution_id": result.get("execution_id"),
                "action_intent_id": result.get("intent_id"),
            }
        return {
            "status": "failed",
            "error": output.get("error") or "GitHub repository creation failed",
            "bound_to_task": False,
            "reconciliation_required": bool(result.get("reconciliation_required")),
        }

    def append_audit_event(self, *, task_id: str, tenant_id: str, workspace_id: str,
                           event_type: str, actor_id: str,
                           payload: dict[str, Any]) -> dict[str, Any]:
        """Append an event for a producer outside this provider.

        The engineering audit chain is workspace-scoped, so a producer that names
        two different scopes is rejected instead of silently collapsing them.
        """
        if not isinstance(tenant_id, str) or tenant_id != workspace_id:
            raise EngineeringConsoleProviderError(
                "engineering_event_tenant_workspace_mismatch"
            )
        return self._append_event(
            task_id=task_id,
            workspace_id=workspace_id,
            event_type=event_type,
            actor_id=actor_id,
            payload=payload,
        )

    def close(self) -> None:
        """Release optional provider clients. Idempotent."""
        close = getattr(self.openhands, "close", None)
        if callable(close):
            close()

    def _append_event(self, *, task_id: str, workspace_id: str, event_type: str,
                      actor_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
        conn = cur = None
        try:
            conn = self._connect()
            cur = conn.cursor()
            # Serialize sequence allocation per task; unique constraints remain the
            # final guard against concurrent writers and transaction retries.
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"{workspace_id}:{task_id}",))
            cur.execute("""SELECT sequence_no,event_hash FROM public.kdo_engineering_console_events
                WHERE tenant_id=%s AND workspace_id=%s AND task_id=%s
                ORDER BY sequence_no DESC LIMIT 1 FOR UPDATE""", (workspace_id, workspace_id, task_id))
            previous = cur.fetchone()
            seq = 1 if previous is None else int(previous[0]) + 1
            previous_hash = "GENESIS" if previous is None else str(previous[1])
            event_id = uuid.uuid4().hex
            created_at = datetime.now(timezone.utc)
            body = {"event_id": event_id, "task_id": task_id, "tenant_id": workspace_id,
                    "workspace_id": workspace_id, "sequence_no": seq, "event_type": event_type,
                    "actor_id": actor_id, "payload_json": encoded, "created_at": created_at.isoformat(),
                    "previous_hash": previous_hash}
            digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            cur.execute("""INSERT INTO public.kdo_engineering_console_events
                (event_id,task_id,tenant_id,workspace_id,sequence_no,event_type,actor_id,payload,
                 created_at,previous_hash,event_hash)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s)""",
                (event_id, task_id, workspace_id, workspace_id, seq, event_type, actor_id,
                 encoded, created_at, previous_hash, digest))
            conn.commit()
            return {**body, "event_hash": digest, "payload": payload}
        except Exception as exc:
            if conn is not None:
                try: conn.rollback()
                except Exception: pass
            raise EngineeringConsoleProviderError("engineering_event_persistence_failed") from exc
        finally:
            if cur is not None:
                try: cur.close()
                except Exception: pass
            if conn is not None:
                try: conn.close()
                except Exception: pass

    def reconcile_workspace(
        self,
        *,
        task_id: str,
        workspace_id: str,
        user_id: str,
    ) -> dict[str, Any]:
        """Restore one task's missing workspace for review; never resume execution."""
        if self._workspace_recovery is None:
            raise EngineeringConsoleProviderError("workspace_recovery_not_configured")
        if not isinstance(user_id, str) or not user_id.strip() or user_id == "authenticated_user":
            raise EngineeringConsoleProviderError("trusted_operator_identity_required")
        if not isinstance(task_id, str) or not task_id.strip() or len(task_id) > 256:
            raise EngineeringConsoleProviderError("invalid_engineering_task_id")
        if not isinstance(workspace_id, str) or not workspace_id.strip():
            raise EngineeringConsoleProviderError("workspace_scope_required")
        try:
            result = self._workspace_recovery.reconcile(
                task_id=task_id,
                tenant_id=workspace_id,
                workspace_id=workspace_id,
                actor_id=user_id,
            )
        except EngineeringTaskNotFound:
            raise
        except Exception as exc:
            if isinstance(exc, EngineeringConsoleProviderError):
                raise
            raise EngineeringConsoleProviderError("workspace_reconciliation_failed") from exc
        if not isinstance(result, dict) or result.get("task_id") != task_id:
            raise EngineeringConsoleProviderError("invalid_workspace_recovery_result")
        if result.get("status") == "restored_for_review":
            try:
                self._append_event(
                    task_id=task_id,
                    workspace_id=workspace_id,
                    event_type="workspace_restored_for_review",
                    actor_id=user_id,
                    payload={
                        "artifact_id": result.get("artifact_id"),
                        "restored_revision": result.get("restored_revision"),
                        "restored_base_revision": result.get("restored_base_revision"),
                        "automatic_resume": False,
                        "release_authorized": False,
                    },
                )
            except Exception:
                # Recovery evidence is already durable; an event projection
                # failure must not turn a successful restoration into a retry.
                pass
        return result

    def capabilities(self, *, workspace_id: str) -> dict[str, Any]:
        if not workspace_id:
            raise EngineeringConsoleProviderError("workspace_scope_required")
        db_ok = False
        conn = cur = None
        try:
            conn = self._connect(); cur = conn.cursor(); cur.execute("SELECT 1"); db_ok = cur.fetchone()[0] == 1
        except Exception:
            db_ok = False
        finally:
            if cur is not None:
                try: cur.close()
                except Exception: pass
            if conn is not None:
                try: conn.close()
                except Exception: pass
        worker_heartbeat: dict[str, Any] | None = None
        try:
            from services.kdo_engineering_worker_heartbeat import (
                PostgresEngineeringWorkerHeartbeatStore,
            )
            worker_heartbeat = PostgresEngineeringWorkerHeartbeatStore(
                self._connect
            ).latest_for_workspace(
                tenant_id=workspace_id,
                workspace_id=workspace_id,
            )
        except Exception:
            # A missing/unreadable heartbeat never becomes a positive capability.
            worker_heartbeat = None

        now = datetime.now(timezone.utc)

        def recent_timestamp(value: Any, *, max_age_seconds: int) -> bool:
            if isinstance(value, str):
                try:
                    value = datetime.fromisoformat(value.replace("Z", "+00:00"))
                except ValueError:
                    return False
            if not isinstance(value, datetime) or value.tzinfo is None:
                return False
            age = (now - value.astimezone(timezone.utc)).total_seconds()
            return 0 <= age <= max_age_seconds

        worker_status = (
            str(worker_heartbeat.get("worker_status") or "unknown")
            if worker_heartbeat else "unknown"
        )
        runtime_provider = (
            str(worker_heartbeat.get("runtime_provider") or "unknown")
            if worker_heartbeat else "unknown"
        )
        runtime_status = (
            str(worker_heartbeat.get("runtime_status") or "unknown")
            if worker_heartbeat else "unknown"
        )
        execution_mode = (
            str(worker_heartbeat.get("execution_mode") or "unknown")
            if worker_heartbeat else "unknown"
        )
        worker_live = bool(
            worker_heartbeat
            and worker_status == "running"
            and recent_timestamp(
                worker_heartbeat.get("last_heartbeat_at"),
                max_age_seconds=45,
            )
        )
        runtime_recent = bool(
            worker_heartbeat
            and runtime_status == "ready"
            and recent_timestamp(
                worker_heartbeat.get("runtime_checked_at"),
                max_age_seconds=120,
            )
        )
        sandbox_execution = bool(
            worker_live
            and runtime_recent
            and runtime_provider == "daytona"
            and execution_mode == "remote"
        )
        runtime_metadata = (
            worker_heartbeat.get("runtime_metadata")
            if worker_heartbeat and isinstance(worker_heartbeat.get("runtime_metadata"), dict)
            else {}
        )
        sandbox_limitations = []
        if not worker_live:
            sandbox_limitations.append(
                "No fresh running Engineering Worker heartbeat is available for this workspace."
            )
        elif not runtime_recent:
            sandbox_limitations.append(
                "The isolated runtime has no recent successful readiness probe."
            )
        elif runtime_provider != "daytona" or execution_mode != "remote":
            sandbox_limitations.append(
                "The configured worker is not using the Daytona remote sandbox runtime."
            )

        return {
            "provider_configured": True,
            "runtime_connected": worker_live and runtime_recent,
            "worker_process_connected": worker_live,
            "database_connected": db_ok,
            "task_persistence": True,
            "persisted_events": True,
            "authoritative_build_job_projection": True,
            "lease_aware_worker_presence": True,
            "plan_submission": True,
            "governed_plan_review": True,
            "governed_build_admission": self._build_admission is not None,
            "build_admission_configuration_error": self._build_admission_error is not None,
            "build_admission_requires_council": True,
            "build_admission_requires_receipt_verification": True,
            "dynamic_agent_planning": self._plan_generator is not None,
            "sandbox_execution": sandbox_execution,
            "sandbox_worker_alive": worker_live,
            "sandbox_worker_status": worker_status,
            "sandbox_worker_id": worker_heartbeat.get("worker_id") if worker_heartbeat else None,
            "sandbox_worker_last_seen_at": worker_heartbeat.get("last_heartbeat_at") if worker_heartbeat else None,
            "sandbox_runtime_provider": runtime_provider,
            "sandbox_runtime_status": runtime_status,
            "sandbox_runtime_checked_at": worker_heartbeat.get("runtime_checked_at") if worker_heartbeat else None,
            "sandbox_image_ref": runtime_metadata.get("image_ref"),
            "sandbox_sdk_version": runtime_metadata.get("sdk_version"),
            "automatic_repair": False,
            "deployment_authority": False,
            "agent_count": 0,
            "planner_configured": self._plan_generator is not None,
            "github_repository_access": (
                self._github is not None and self._github_workspace_id == workspace_id
            ),
            "github_repository_selection": (
                self._github is not None and self._github_workspace_id == workspace_id
            ),
            "github_repository_creation": (
                self._github is not None
                and self._github_workspace_id == workspace_id
                and self._github_repository_creation_enabled
                and self._github_repository_creation_kernel is not None
            ),
            "workspace_recovery": self._workspace_recovery is not None,
            "follow_up_messages": True,
            "follow_up_dispatch": self._follow_up_dispatcher is not None,
            "workspace_id": workspace_id,
            "limitations": [
                *([] if self._plan_generator is not None else ["Dynamic agent planning is not connected to this provider."]),
                *([] if self._build_admission is not None else [
                    "Governed build admission is disabled or unavailable; no build job can be queued from this console."
                ]),
                *([] if self._build_admission_error is None else [
                    "Build admission was requested by configuration but its dependencies did not initialize; admission remains fail-closed."
                ]),
                *sandbox_limitations,
                "Build/test execution remains separate from Council admission and still requires an approved, receipt-verified job before a worker may claim it.",
                *([] if self._github is not None and self._github_workspace_id == workspace_id else [
                    "GitHub repository selection is unavailable for this workspace; a workspace-bound GitHub connection is required."
                ]),
                *([] if self._github_repository_creation_enabled else [
                    "GitHub repository creation is disabled until its explicit feature flag is enabled."
                ]),
                *([] if self._follow_up_dispatcher is not None else [
                    "Follow-up messages are durably recorded and audited, but no task-agent or planner consumer is wired, so they are not delivered to an agent."
                ]),
            ],
        }

    def _load_build_jobs(self, *, tenant_id: str, workspace_id: str,
                         task_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Read authoritative queue/lease state for the task board in one scoped query."""
        if not task_ids:
            return {}
        conn = cur = None
        try:
            conn = self._connect()
            cur = conn.cursor()
            cur.execute("""SELECT job_id,task_id,status,attempts,lease_owner,lease_expires_at,
                                  created_at,updated_at
                FROM public.kdo_engineering_build_jobs
                WHERE tenant_id=%s AND workspace_id=%s AND task_id = ANY(%s)""",
                (tenant_id, workspace_id, task_ids))
            result = {}
            for row in cur.fetchall():
                job_id, task_id, status, attempts, lease_owner, lease_expires_at, created_at, updated_at = row
                result[str(task_id)] = {
                    "job_id": str(job_id), "task_id": str(task_id), "status": str(status),
                    "attempts": int(attempts), "lease_owner": lease_owner,
                    "lease_expires_at": lease_expires_at.isoformat() if hasattr(lease_expires_at, "isoformat") else lease_expires_at,
                    "created_at": created_at.isoformat() if hasattr(created_at, "isoformat") else str(created_at),
                    "updated_at": updated_at.isoformat() if hasattr(updated_at, "isoformat") else str(updated_at),
                }
            return result
        except Exception as exc:
            raise EngineeringConsoleProviderError("engineering_build_job_projection_unavailable") from exc
        finally:
            if cur is not None:
                try: cur.close()
                except Exception: pass
            if conn is not None:
                try: conn.close()
                except Exception: pass

    def list_tasks(self, *, workspace_id: str, limit: int) -> dict[str, Any]:
        items = self.tasks.list_scope(tenant_id=workspace_id, workspace_id=workspace_id, limit=min(max(int(limit), 1), 100))
        jobs = self._load_build_jobs(tenant_id=workspace_id, workspace_id=workspace_id,
                                     task_ids=[item.task_id for item in items])
        return {"tasks": [_task_payload(item, build_job=jobs.get(item.task_id)) for item in items]}

    def submit_task(self, *, workspace_id: str, user_id: str, objective: str,
                    acceptance_criteria: list[str], idempotency_key: str | None) -> dict[str, Any]:
        if not workspace_id or not user_id:
            raise EngineeringConsoleProviderError("authenticated_workspace_and_user_required")
        criteria = tuple(acceptance_criteria or ["Deliver the requested change and report verifiable acceptance evidence."])
        key = (idempotency_key or "").strip() or uuid.uuid4().hex
        task = EngineeringTaskContract(
            task_id=uuid.uuid4().hex,
            tenant_id=workspace_id,
            workspace_id=workspace_id,
            objective=objective,
            acceptance_criteria=criteria,
            idempotency_key=key,
            status=EngineeringTaskStatus.PROPOSED,
            metadata={"submitted_by": user_id, "intake_source": "kdo_control_plane"},
        )
        stored = self.tasks.create(task)
        # Repository idempotency can return an existing task. Do not append a
        # duplicate submission event for a retry of the same request.
        existing_events = self.list_events(task_id=stored.task_id, workspace_id=workspace_id, after_sequence=0, limit=500)["events"]
        if stored.task_id == task.task_id or not any(event.get("event_type") == "task_submitted" for event in existing_events):
            self._append_event(task_id=stored.task_id, workspace_id=workspace_id,
                event_type="task_submitted", actor_id=user_id,
                payload={"objective": stored.objective, "revision": stored.revision,
                         "status": stored.status.value, "acceptance_criteria": list(stored.acceptance_criteria)})
        return _task_payload(stored)

    def get_task(self, *, task_id: str, workspace_id: str) -> dict[str, Any] | None:
        try:
            task = self.tasks.get(task_id, tenant_id=workspace_id, workspace_id=workspace_id)
        except EngineeringTaskNotFound:
            return None
        jobs = self._load_build_jobs(tenant_id=workspace_id, workspace_id=workspace_id, task_ids=[task_id])
        return _task_payload(task, build_job=jobs.get(task_id))

    def append_follow_up(
        self,
        *,
        task_id: str,
        workspace_id: str,
        user_id: str,
        message: Any,
        idempotency_key: Any = None,
    ) -> dict[str, Any]:
        """Record one operator follow-up on an existing task and report delivery truthfully.

        The task id and pinned repository revision are preserved: this method never
        creates a task, never approves a plan, never queues or starts a build, and
        never writes code. Delivery to an agent/planner happens only through an
        explicitly injected dispatcher; otherwise the message is durably recorded
        and audited as awaiting a consumer.
        """
        if not isinstance(workspace_id, str) or not workspace_id.strip():
            raise EngineeringConsoleProviderError("workspace_scope_required")
        if (
            not isinstance(user_id, str)
            or not user_id.strip()
            or user_id.strip() == "authenticated_user"
        ):
            raise EngineeringConsoleProviderError("trusted_operator_identity_required")
        if not isinstance(task_id, str) or not task_id.strip() or len(task_id) > 256:
            raise EngineeringConsoleProviderError("invalid_engineering_task_id")
        body, key = normalize_follow_up(message=message, idempotency_key=idempotency_key)

        # Scope-aware read: a task owned by another tenant/workspace is a 404, never
        # an existence oracle. This also yields the immutable revision pin.
        task = self.tasks.get(task_id.strip(), tenant_id=workspace_id, workspace_id=workspace_id)
        if task.status in TERMINAL_STATUSES:
            raise EngineeringFollowUpRejected("engineering_task_terminal_state")

        record, replayed = self.messages.create(
            tenant_id=workspace_id,
            workspace_id=workspace_id,
            task_id=task.task_id,
            actor_id=user_id,
            body=body,
            idempotency_key=key,
        )

        # Persist exactly one audit event per durable message. A retry after an
        # event-persistence failure re-attempts the same append (event_sequence_no
        # is still NULL) rather than duplicating the message or silently accepting.
        if record.get("event_sequence_no") is None:
            event = self._append_event(
                task_id=task.task_id,
                workspace_id=workspace_id,
                event_type="follow_up_message_recorded",
                actor_id=user_id,
                payload={
                    "message_id": record["message_id"],
                    "correlation_id": record["correlation_id"],
                    "idempotency_key": record["idempotency_key"],
                    "message": record["body"],
                    "message_digest": record["body_digest"],
                    "message_length": len(record["body"]),
                    "delivery_state": record["delivery_state"],
                    "task_status": task.status.value,
                    "task_revision": task.revision,
                    "repository_ref": task.repository_ref,
                    "base_revision": task.base_revision,
                    "approval_triggered": False,
                    "execution_started": False,
                },
            )
            record = self.messages.mark_event_recorded(
                record["message_id"],
                tenant_id=workspace_id,
                workspace_id=workspace_id,
                task_id=task.task_id,
                sequence_no=int(event["sequence_no"]),
            )

        delivery = self._deliver_follow_up(
            task=task, record=record, workspace_id=workspace_id, actor_id=user_id,
        )
        record = delivery.pop("record")
        return {
            "task_id": task.task_id,
            "workspace_id": workspace_id,
            "status": "queued" if delivery["status"] == "queued" else "accepted",
            "message_id": record["message_id"],
            "correlation_id": record["correlation_id"],
            "idempotency_key": record["idempotency_key"],
            "sequence_no": record["event_sequence_no"],
            "replayed": replayed,
            "task_status": task.status.value,
            "task_revision": task.revision,
            "repository_ref": task.repository_ref,
            "base_revision": task.base_revision,
            "delivery": delivery,
            "agent_dispatched": delivery.get("dispatched") is True,
            "consumer_integration": (
                "wired" if self._follow_up_dispatcher is not None else "not_wired"
            ),
            "approval_triggered": False,
            "execution_started": False,
            "recorded_at": record["created_at"],
        }

    def _deliver_follow_up(self, *, task: EngineeringTaskContract, record: dict[str, Any],
                           workspace_id: str, actor_id: str) -> dict[str, Any]:
        """Attempt one delivery attempt and return a truthful delivery projection."""
        if record["delivery_state"] == DELIVERY_DISPATCHED:
            return {
                "status": "dispatched",
                "consumer": record["delivery_consumer"],
                "dispatched": True,
                "retryable": False,
                "record": record,
            }
        if self._follow_up_dispatcher is None:
            return {
                "status": "recorded_pending_consumer",
                "consumer": None,
                "dispatched": False,
                "retryable": False,
                "detail": (
                    "No engineering follow-up consumer is wired. The message is durably "
                    "recorded and auditable, but it has not reached a task agent or planner."
                ),
                "record": record,
            }
        try:
            result = self._follow_up_dispatcher.dispatch(
                task={
                    "task_id": task.task_id,
                    "workspace_id": task.workspace_id,
                    "status": task.status.value,
                    "revision": task.revision,
                    "objective": task.objective,
                    "repository_ref": task.repository_ref,
                    "base_revision": task.base_revision,
                },
                message={
                    "message_id": record["message_id"],
                    "body": record["body"],
                    "correlation_id": record["correlation_id"],
                    "actor_id": actor_id,
                },
                workspace_id=workspace_id,
                actor_id=actor_id,
            )
        except Exception as exc:
            return self._record_dispatch_failure(
                task=task, record=record, workspace_id=workspace_id,
                reason=f"follow_up_dispatch_failed:{type(exc).__name__}",
            )
        status = (
            str(result.get("status") or "").strip().lower()
            if isinstance(result, dict) else ""
        )
        if status not in {"queued", "delivered", "dispatched"}:
            return self._record_dispatch_failure(
                task=task, record=record, workspace_id=workspace_id,
                reason="follow_up_dispatch_failed:invalid_consumer_result",
            )
        consumer = (
            result.get("consumer")
            if isinstance(result, dict) and isinstance(result.get("consumer"), str)
            and result.get("consumer", "").strip()
            else "engineering_task_agent"
        )
        updated = self.messages.record_dispatch_outcome(
            record["message_id"],
            tenant_id=workspace_id,
            workspace_id=workspace_id,
            task_id=task.task_id,
            delivery_state=DELIVERY_DISPATCHED,
            consumer=consumer,
            error=None,
        )
        try:
            self._append_event(
                task_id=task.task_id,
                workspace_id=workspace_id,
                event_type="follow_up_message_dispatched",
                actor_id=actor_id,
                payload={
                    "message_id": record["message_id"],
                    "correlation_id": record["correlation_id"],
                    "consumer": consumer,
                    "attempt": updated["dispatch_attempts"],
                    "approval_triggered": False,
                    "execution_started": False,
                },
            )
        except Exception:
            # Delivery is already durable; a projection failure must not turn a
            # successful dispatch into a retry that could double-deliver.
            pass
        return {
            "status": "queued" if status == "queued" else "dispatched",
            "consumer": consumer,
            "dispatched": True,
            "retryable": False,
            "record": updated,
        }

    def _record_dispatch_failure(self, *, task: EngineeringTaskContract, record: dict[str, Any],
                                 workspace_id: str, reason: str) -> dict[str, Any]:
        sanitized = str(reason)[:160]
        updated = self.messages.record_dispatch_outcome(
            record["message_id"],
            tenant_id=workspace_id,
            workspace_id=workspace_id,
            task_id=task.task_id,
            delivery_state=DELIVERY_DISPATCH_FAILED,
            consumer=None,
            error=sanitized,
        )
        try:
            self._append_event(
                task_id=task.task_id,
                workspace_id=workspace_id,
                event_type="follow_up_message_dispatch_failed",
                actor_id=record["actor_id"],
                payload={
                    "message_id": record["message_id"],
                    "correlation_id": record["correlation_id"],
                    "error": sanitized,
                    "attempt": updated["dispatch_attempts"],
                    "retryable": True,
                    "approval_triggered": False,
                    "execution_started": False,
                },
            )
        except Exception:
            pass
        return {
            "status": "dispatch_failed",
            "consumer": None,
            "dispatched": False,
            "retryable": True,
            "detail": (
                "The message is durably recorded, but delivery to a task agent failed. "
                "Retry with the same idempotency key."
            ),
            "record": updated,
        }

    def list_events(self, *, task_id: str, workspace_id: str, after_sequence: int, limit: int) -> dict[str, Any]:
        conn = cur = None
        try:
            conn = self._connect(); cur = conn.cursor()
            cur.execute("""SELECT event_id,task_id,sequence_no,event_type,actor_id,payload,created_at,previous_hash,event_hash
                FROM public.kdo_engineering_console_events WHERE tenant_id=%s AND workspace_id=%s AND task_id=%s
                AND sequence_no>%s ORDER BY sequence_no LIMIT %s""",
                (workspace_id, workspace_id, task_id, max(0, after_sequence), min(max(limit, 1), 500)))
            rows = cur.fetchall()
            events = []
            for row in rows:
                payload = row[5] if isinstance(row[5], dict) else json.loads(row[5] or "{}")
                events.append({"event_id": row[0], "task_id": row[1], "sequence_no": row[2],
                    "event_type": row[3], "actor_id": row[4], "payload": payload,
                    "created_at": row[6].isoformat() if hasattr(row[6], "isoformat") else str(row[6]),
                    "previous_hash": row[7], "event_hash": row[8]})
            return {"events": events}
        except Exception as exc:
            raise EngineeringConsoleProviderError("engineering_event_read_failed") from exc
        finally:
            if cur is not None:
                try: cur.close()
                except Exception: pass
            if conn is not None:
                try: conn.close()
                except Exception: pass

    async def admit_build(self, *, task_id: str, workspace_id: str, user_id: str) -> dict[str, Any]:
        """Request one Council + Action Kernel admission; never execute the queued job."""
        if self._build_admission is None:
            raise EngineeringConsoleProviderError(
                "governed_build_admission_disabled_or_unavailable"
            )
        if (
            not isinstance(user_id, str)
            or not user_id.strip()
            or user_id.strip() == "authenticated_user"
        ):
            raise EngineeringConsoleProviderError("trusted_operator_identity_required")
        task = self.tasks.get(task_id, tenant_id=workspace_id, workspace_id=workspace_id)
        _verified_task_repository_binding(task)
        try:
            return await self._build_admission.admit(
                task_id=task_id,
                workspace_id=workspace_id,
                actor_id=user_id,
            )
        except Exception as exc:
            from services.kdo_engineering_phase16_2 import Phase162Error
            from services.kdo_engineering_phase16_3 import Phase163Error
            from services.kdo_engineering_governed_actions import GovernedEngineeringActionError
            from services.kdo_engineering_console_admission import (
                EngineeringBuildAdmissionConfigurationError,
            )
            if isinstance(exc, (
                ValueError,
                EngineeringConsoleProviderError,
                Phase162Error,
                Phase163Error,
                GovernedEngineeringActionError,
                EngineeringBuildAdmissionConfigurationError,
            )):
                raise
            raise EngineeringConsoleProviderError("governed_build_admission_failed") from exc

    def generate_plan(self, *, task_id: str, workspace_id: str) -> dict[str, Any]:
        if self._plan_generator is None:
            raise EngineeringConsoleProviderError("dynamic_planner_not_configured")
        task = self.tasks.get(task_id, tenant_id=workspace_id, workspace_id=workspace_id)
        if task.status != EngineeringTaskStatus.PROPOSED:
            raise EngineeringConsoleProviderError("planning_requires_proposed_task")
        if task.evidence.get("plan_review", {}).get("state") in {"submitted", "approved", "rejected"}:
            raise EngineeringConsoleProviderError("plan_already_submitted")
        binding = _verified_task_repository_binding(task)
        try:
            proposal = self._plan_generator(task={
                "task_id": task.task_id,
                "objective": task.objective,
                "acceptance_criteria": list(task.acceptance_criteria),
                "repository_ref": task.repository_ref,
                "base_revision": task.base_revision,
                "repository_binding": binding,
            }, workspace_id=workspace_id)
        except Exception as exc:
            # Preserve only the planner's sanitized diagnostic code. Never return
            # provider payloads, prompts, credentials, or exception text to clients.
            from services.kdo_engineering_phase16_11_planner import EngineeringPlannerError
            if isinstance(exc, EngineeringPlannerError):
                reason = str(exc)[:140]
                raise EngineeringConsoleProviderError(f"dynamic_planning_failed:{reason}") from exc
            raise EngineeringConsoleProviderError("dynamic_planning_failed:unexpected_planner_error") from exc
        if not isinstance(proposal, dict) or not isinstance(proposal.get("steps"), list):
            raise EngineeringConsoleProviderError("invalid_planner_response")
        return {"task_id": task.task_id, "revision": task.revision, **proposal}

    def submit_plan(self, *, task_id: str, workspace_id: str, user_id: str, steps: list[str], assignments: list[dict[str, Any]] | None = None, summary: str | None = None, planner: dict[str, Any] | None = None) -> dict[str, Any]:
        if not steps or any(not isinstance(step, str) or not step.strip() for step in steps):
            raise ValueError("plan_must_contain_nonempty_steps")
        task = self.tasks.get(task_id, tenant_id=workspace_id, workspace_id=workspace_id)
        if task.evidence.get("plan_review", {}).get("state") in {"submitted", "approved", "rejected"}:
            raise EngineeringConsoleProviderError("plan_already_submitted")
        if task.status != EngineeringTaskStatus.PROPOSED:
            raise EngineeringConsoleProviderError("plan_submission_requires_proposed_task")
        _verified_task_repository_binding(task)
        normalized = [step.strip() for step in steps]
        normalized_assignments = None
        if assignments is not None:
            try:
                from services.kdo_engineering_phase16_11_planner import _validate_assignments
                normalized_assignments = _validate_assignments(assignments)
            except Exception as exc:
                raise EngineeringConsoleProviderError("invalid_specialist_assignments") from exc
        if summary is not None and (not isinstance(summary, str) or len(summary) > 4000):
            raise EngineeringConsoleProviderError("invalid_plan_summary")
        if planner is not None and not isinstance(planner, dict):
            raise EngineeringConsoleProviderError("invalid_planner_evidence")
        digest = hashlib.sha256(json.dumps(normalized, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
        plan_review = {"state": "submitted", "steps": normalized,
            "digest": digest, "submitted_by": user_id}
        if normalized_assignments is not None:
            plan_review["assignments"] = normalized_assignments
            plan_review["assignments_digest"] = hashlib.sha256(
                json.dumps(normalized_assignments, sort_keys=True, ensure_ascii=False,
                           separators=(",", ":")).encode("utf-8")
            ).hexdigest()
        if summary:
            plan_review["summary"] = summary.strip()
        if planner:
            # Planner metadata is retained as unverified proposal evidence.
            plan_review["planner"] = {**planner, "trust": "model_proposal_unverified"}
        updated = self.tasks.update_evidence(task_id, tenant_id=workspace_id, workspace_id=workspace_id,
            expected_revision=task.revision, evidence={"plan_review": plan_review})
        self._append_event(task_id=task_id, workspace_id=workspace_id, event_type="plan_submitted", actor_id=user_id,
            payload={"revision": updated.revision, "step_count": len(normalized), "plan_digest": digest})
        return _task_payload(updated)

    def decide(self, *, task_id: str, workspace_id: str, user_id: str, decision: str,
               expected_revision: int) -> dict[str, Any]:
        if decision not in {"approve", "reject"}:
            raise ValueError("invalid_decision")
        updated = self.tasks.review_plan_atomically(task_id, tenant_id=workspace_id, workspace_id=workspace_id,
            expected_revision=expected_revision, reviewer_id=user_id, approve=(decision == "approve"),
            reason="Reviewed through KDO Control Plane")
        self._append_event(task_id=task_id, workspace_id=workspace_id, event_type=f"plan_{decision}d", actor_id=user_id,
            payload={"revision": updated.revision, "status": updated.status.value, "decision": decision})
        return {**_task_payload(updated), "decision": decision, "status": updated.status.value}


def create_console_provider_from_environment() -> PostgresEngineeringConsoleProvider | None:
    """Configure only when an explicit dedicated engineering DSN is supplied."""
    dsn = os.getenv("KDO_ENGINEERING_DATABASE_URL", "").strip()
    if not dsn:
        return None
    try:
        import psycopg
    except ImportError as exc:
        raise RuntimeError("KDO_ENGINEERING_DATABASE_URL_requires_psycopg3") from exc
    plan_generator = None
    try:
        from ai.gateway import get_llm_gateway
        from services.kdo_engineering_phase16_11_planner import make_engineering_plan_generator
        gateway = get_llm_gateway()
        if callable(getattr(gateway, "complete_structured", None)):
            plan_generator = make_engineering_plan_generator(gateway)
    except Exception:
        # Optional planning remains truthfully unavailable; do not break app boot.
        plan_generator = None
    connection_factory = lambda: psycopg.connect(dsn, connect_timeout=5)
    build_admission = None
    build_admission_error = None
    admission_flag = os.getenv("KDO_ENGINEERING_BUILD_ADMISSION_ENABLED", "").strip().lower()
    if admission_flag == "true":
        try:
            from services.supabase import get_service_client_from_settings
            from services.action_kernel import build_default_action_kernel
            from services.kdo_engineering_console_admission import (
                PostgresEngineeringBuildAdmission,
            )

            db = get_service_client_from_settings()
            if db is None or not callable(getattr(db, "table", None)):
                raise RuntimeError("canonical_supabase_service_client_required")
            action_kernel = build_default_action_kernel(db=db, allow_in_memory=False)
            build_admission = PostgresEngineeringBuildAdmission(
                connection_factory=connection_factory,
                action_kernel=action_kernel,
                agent_id=os.getenv(
                    "KDO_ENGINEERING_BUILD_ADMISSION_AGENT_ID",
                    "kdo-engineering-console",
                ).strip(),
            )
        except Exception as exc:
            # Keep read-only task/plan visibility available, but fail closed for
            # admission. Do not silently substitute an in-memory Action Kernel.
            build_admission_error = type(exc).__name__
    workspace_recovery = None
    try:
        from services.supabase import get_service_client_from_settings
        from services.kdo_engineering_workspace_recovery import build_workspace_recovery_service

        recovery_db = get_service_client_from_settings()
        workspace_recovery = build_workspace_recovery_service(
            connection_factory=connection_factory,
            storage_client=recovery_db,
        )
    except Exception:
        # Recovery remains unavailable until the private Storage migration
        # and server-side service client are both ready.
        workspace_recovery = None

    github_adapter = None
    github_workspace_id = (
        os.getenv("KDO_ENGINEERING_GITHUB_WORKSPACE_ID", "").strip()
        or os.getenv("DEFAULT_WORKSPACE_ID", "").strip()
    )
    github_token = os.getenv("GITHUB_ACCESS_TOKEN", "").strip()
    repository_creation_enabled = (
        os.getenv("KDO_ENGINEERING_GITHUB_REPOSITORY_CREATE_ENABLED", "").strip().lower()
        == "true"
    )
    if github_token and github_workspace_id:
        try:
            from services.connectors.github_adapter import GitHubAdapter
            github_adapter = GitHubAdapter(
                token=github_token,
                allow_mutations=repository_creation_enabled,
                allow_high_risk=repository_creation_enabled,
            )
        except Exception:
            # Keep repository access visibly unavailable; never substitute an
            # unscoped or in-memory credential source.
            github_adapter = None
    github_repository_creation_kernel = None
    if repository_creation_enabled and github_adapter is not None and github_workspace_id:
        try:
            from services.supabase import get_service_client_from_settings
            from services.action_kernel import ActionKernel
            from services.sector_github_repository_creation_execution import (
                register_github_repository_creation_action,
            )

            governance_db = get_service_client_from_settings()
            if governance_db is None or not callable(getattr(governance_db, "table", None)):
                raise RuntimeError("durable_action_kernel_database_required")
            github_repository_creation_kernel = ActionKernel(
                governance_db,
                allow_in_memory=False,
            )
            register_github_repository_creation_action(
                github_repository_creation_kernel,
                github_adapter,
                workspace_id=github_workspace_id,
            )
        except Exception:
            # Keep creation unavailable unless its durable Action Kernel and
            # workspace-bound decision contract both initialize successfully.
            github_repository_creation_kernel = None
    provider = PostgresEngineeringConsoleProvider(
        connection_factory,
        plan_generator=plan_generator,
        build_admission=build_admission,
        build_admission_error=build_admission_error,
        github_adapter=github_adapter,
        github_workspace_id=github_workspace_id,
        github_repository_creation_enabled=repository_creation_enabled,
        github_repository_creation_kernel=github_repository_creation_kernel,
        workspace_recovery=workspace_recovery,
    )
    # OpenHands Cloud dispatch is composed only when its own flag is on, and it
    # reuses this provider's task repository and durable audit chain. Disabled
    # composition returns None: no client, no store, no network, no boot cost.
    try:
        from services.kdo_engineering_openhands_dispatch import (
            build_openhands_dispatch_service_from_environment,
        )

        provider.openhands = build_openhands_dispatch_service_from_environment(
            tasks_repo=provider.tasks,
            connection_factory=connection_factory,
            audit_sink=provider.append_audit_event,
        )
    except Exception as exc:
        # Fail closed and stay visible; never substitute an unaudited store.
        logger.error(
            "OpenHands Cloud dispatch composition failed: %s", type(exc).__name__
        )
        provider.openhands = None
    return provider
