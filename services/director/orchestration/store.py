"""Supabase persistence boundary for the Director mission runtime.

All mission writes go through versioned, idempotent RPCs. This class never
writes directly to director_missions or director_mission_events.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence
import uuid

from ..utils import safe


class MissionRuntimeStoreError(RuntimeError):
    """Durable mission state could not be read or acknowledged."""


@dataclass(frozen=True)
class MissionEventWrite:
    scope_type: str
    workspace_id: str | None
    mission_id: str
    expected_version: int
    idempotency_key: str
    request_fingerprint: str
    event_type: str
    actor_type: str
    actor_id: str
    correlation_id: str
    payload: Mapping[str, Any]
    state_snapshot: Mapping[str, Any]
    evidence_refs: Sequence[Mapping[str, Any]] = field(default_factory=tuple)
    recipient_type: str | None = None
    recipient_id: str | None = None
    task_id: str | None = None
    message_id: str | None = None
    thread_id: str | None = None
    round_number: int = 0
    status: str | None = None
    phase: str | None = None
    task_sync: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.scope_type not in {"workspace", "platform"}:
            raise ValueError("invalid_mission_scope_type")
        if self.scope_type == "workspace" and not str(self.workspace_id or "").strip():
            raise ValueError("workspace_mission_requires_workspace_id")
        if self.scope_type == "platform" and self.workspace_id is not None:
            raise ValueError("platform_mission_cannot_have_workspace_id")
        for name in ("mission_id", "idempotency_key", "request_fingerprint",
                     "event_type", "actor_type", "actor_id", "correlation_id"):
            if not str(getattr(self, name) or "").strip():
                raise ValueError(f"{name}_required")
        if len(self.request_fingerprint) != 64:
            raise ValueError("request_fingerprint_must_be_sha256_hex")
        if self.expected_version < 0 or self.round_number < 0:
            raise ValueError("mission_version_and_round_must_be_nonnegative")
        if not isinstance(self.payload, Mapping) or not isinstance(self.state_snapshot, Mapping):
            raise TypeError("mission_event_payload_and_snapshot_must_be_mappings")
        if self.recipient_type is None and self.recipient_id is not None:
            raise ValueError("recipient_id_requires_recipient_type")
        if self.recipient_type is not None and not str(self.recipient_id or "").strip():
            raise ValueError("recipient_type_requires_recipient_id")


class MissionRuntimeStore:
    """Durable mission state/event access layered on Director's pooled store."""

    MAX_EVENT_READ_LIMIT = 500
    # One page is not the whole journal. History reads walk pages up to this
    # hard ceiling and report truncation instead of treating the page size as
    # the length of the mission history.
    MAX_EVENT_SCAN_LIMIT = 5000

    def __init__(self, director_store: Any) -> None:
        if not hasattr(director_store, "supabase") or not hasattr(director_store, "_execute_with_retry"):
            raise TypeError("MissionRuntimeStore_requires_AsyncSupabaseStore")
        self._store = director_store

    def authority_store(self):
        """Build the execution-authority gate over the durable admission store."""
        if getattr(self._store, "supabase", None) is None:
            return None
        from ..execution_authority import (
            MissionExecutionAuthority,
            SupabaseMissionAuthorityStore,
        )

        return MissionExecutionAuthority(SupabaseMissionAuthorityStore(self._store))

    async def get_workspace_admission_policy_record(
        self, workspace_id: str
    ) -> dict[str, Any] | None:
        """Read the exact persisted workspace policy; never synthesize a default."""
        if not str(workspace_id or "").strip():
            raise ValueError("workspace_id_required_for_policy_read")
        from ..workspace_admission_policy_store import WorkspaceAdmissionPolicyStore

        record = await WorkspaceAdmissionPolicyStore(self._store.supabase).get(workspace_id)
        if record is None:
            return None
        return {
            "workspace_id": workspace_id,
            "policy": dict(record["policy"]),
            "revision": int(record["revision"]),
            "updated_at": record.get("updated_at"),
        }

    async def _execute(self, operation: str, fn):
        result = await self._store._execute_with_retry(operation, fn)
        if result is None:
            raise MissionRuntimeStoreError(f"mission_store_unavailable:{operation}")
        return result

    @staticmethod
    def _payload(response: Any) -> dict[str, Any] | None:
        payload = getattr(response, "data", None)
        if isinstance(payload, list) and payload:
            payload = payload[0]
        return payload if isinstance(payload, dict) else None

    async def reserve_engine_capacity(
        self,
        *,
        engine_id: str,
        scope_type: str,
        workspace_id: str | None,
        mission_id: str,
        task_id: str,
        attempt_id: str,
        max_concurrency: int,
        lease_seconds: int,
    ) -> dict[str, Any]:
        """Reserve one shared engine slot using an idempotent lease token."""
        if scope_type not in {"workspace", "platform"}:
            raise ValueError("engine_capacity_scope_invalid")
        if scope_type == "workspace" and not str(workspace_id or "").strip():
            raise ValueError("engine_capacity_workspace_required")
        if scope_type == "platform" and workspace_id is not None:
            raise ValueError("engine_capacity_platform_workspace_must_be_null")
        if not all(str(value or "").strip() for value in (engine_id, mission_id, task_id, attempt_id)):
            raise ValueError("engine_capacity_identity_required")
        if not 1 <= int(max_concurrency) <= 64 or not 1 <= int(lease_seconds) <= 900:
            raise ValueError("engine_capacity_limits_invalid")

        # The token is stable across the pooled store's bounded transport retry:
        # the SQL RPC can safely return the already reserved lease after a lost
        # response without creating a second active slot.
        lease_token = str(uuid.uuid4())
        params = {
            "p_engine_id": engine_id,
            "p_scope_type": scope_type,
            "p_workspace_id": workspace_id,
            "p_mission_id": mission_id,
            "p_task_id": task_id,
            "p_attempt_id": attempt_id,
            "p_max_concurrency": int(max_concurrency),
            "p_lease_token": lease_token,
            "p_lease_seconds": int(lease_seconds),
        }
        response = await self._execute(
            "reserve shared Director native-engine capacity",
            lambda: self._store.supabase.rpc("reserve_director_engine_capacity", params).execute(),
        )
        payload = self._payload(response)
        if payload is None:
            raise MissionRuntimeStoreError("engine_capacity_reservation_unacknowledged")
        return payload

    async def release_engine_capacity(
        self, *, lease_id: str, lease_token: str
    ) -> bool:
        """Release exactly the lease identified by its opaque id and token."""
        if not str(lease_id or "").strip() or not str(lease_token or "").strip():
            raise ValueError("engine_capacity_release_identity_required")
        params = {"p_lease_id": lease_id, "p_lease_token": lease_token}
        response = await self._execute(
            "release shared Director native-engine capacity",
            lambda: self._store.supabase.rpc("release_director_engine_capacity", params).execute(),
        )
        payload = self._payload(response)
        if payload is None:
            raise MissionRuntimeStoreError("engine_capacity_release_unacknowledged")
        return bool(payload.get("released"))

    async def admit_workspace_mission(
        self,
        *,
        workspace_id: str,
        idempotency_key: str,
        plan_id: str,
        mission_id: str,
        request_fingerprint: str,
        tasks: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any] | None:
        """Admit tasks and create the durable mission aggregate/event atomically."""
        if not workspace_id or not idempotency_key or not plan_id or not mission_id:
            raise ValueError("workspace_mission_admission_identity_required")
        if len(request_fingerprint) != 64:
            raise ValueError("request_fingerprint_must_be_sha256_hex")
        params = {
            "p_workspace_id": workspace_id,
            "p_idempotency_key": idempotency_key,
            "p_plan_id": plan_id,
            "p_mission_id": mission_id,
            "p_request_fingerprint": request_fingerprint,
            "p_tasks": safe(list(tasks)),
        }
        response = await self._execute(
            "stage Director mission v2",
            lambda: self._store.supabase.rpc("stage_director_mission_v2", params).execute(),
        )
        return self._payload(response)

    async def admit_platform_recovery_mission(
        self,
        *,
        idempotency_key: str,
        mission_id: str,
        request_fingerprint: str,
        correlation_id: str,
        tasks: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any] | None:
        """Atomically admit a platform recovery mission without a workspace or plan.

        Tasks are created as platform-scoped approval_required records. This
        admission grants no authority to retry jobs or replay publication.
        """
        if not idempotency_key or not mission_id or not correlation_id:
            raise ValueError("platform_recovery_admission_identity_required")
        if len(request_fingerprint) != 64:
            raise ValueError("request_fingerprint_must_be_sha256_hex")
        if not 1 <= len(tasks) <= 12:
            raise ValueError("platform_recovery_task_count_out_of_range")
        params = {
            "p_idempotency_key": idempotency_key,
            "p_mission_id": mission_id,
            "p_request_fingerprint": request_fingerprint,
            "p_correlation_id": correlation_id,
            "p_tasks": safe(list(tasks)),
        }
        response = await self._execute(
            "stage platform Director recovery mission",
            lambda: self._store.supabase.rpc(
                "stage_director_platform_recovery_mission", params
            ).execute(),
        )
        return self._payload(response)

    async def admit_platform_incident_mission(
        self,
        *,
        idempotency_key: str,
        mission_id: str,
        request_fingerprint: str,
        correlation_id: str,
        incident: Mapping[str, Any],
        tasks: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any] | None:
        """Atomically admit a platform-scoped incident investigation mission.

        Incident investigations have their own durable admission ledger and
        lifecycle; they are not automation-job recovery missions.
        """
        if not idempotency_key or not mission_id or not correlation_id:
            raise ValueError("platform_incident_admission_identity_required")
        if len(request_fingerprint) != 64:
            raise ValueError("platform_incident_fingerprint_must_be_sha256_hex")
        if not isinstance(incident, Mapping) or not str(incident.get("incident_id") or "").strip():
            raise ValueError("platform_incident_identity_required")
        if not 1 <= len(tasks) <= 12:
            raise ValueError("platform_incident_task_count_out_of_range")
        params = {
            "p_idempotency_key": idempotency_key,
            "p_mission_id": mission_id,
            "p_request_fingerprint": request_fingerprint,
            "p_correlation_id": correlation_id,
            "p_incident": safe(dict(incident)),
            "p_tasks": safe(list(tasks)),
        }
        response = await self._execute(
            "stage platform Director incident investigation mission",
            lambda: self._store.supabase.rpc(
                "stage_director_platform_incident_mission", params
            ).execute(),
        )
        return self._payload(response)

    async def append_event(self, event: MissionEventWrite) -> dict[str, Any] | None:
        """Append one durable event and atomically advance mission version/state."""
        params = {
            "p_scope_type": event.scope_type,
            "p_workspace_id": event.workspace_id,
            "p_mission_id": event.mission_id,
            "p_expected_version": event.expected_version,
            "p_idempotency_key": event.idempotency_key,
            "p_request_fingerprint": event.request_fingerprint,
            "p_event_type": event.event_type,
            "p_actor_type": event.actor_type,
            "p_actor_id": event.actor_id,
            "p_recipient_type": event.recipient_type,
            "p_recipient_id": event.recipient_id,
            "p_task_id": event.task_id,
            "p_message_id": event.message_id,
            "p_thread_id": event.thread_id,
            "p_round_number": event.round_number,
            "p_correlation_id": event.correlation_id,
            "p_payload": safe(dict(event.payload)),
            "p_evidence_refs": safe(list(event.evidence_refs)),
            "p_status": event.status,
            "p_phase": event.phase,
            "p_state_snapshot": safe(dict(event.state_snapshot)),
        }
        response = await self._execute(
            "append Director mission event with atomic task sync",
            lambda: self._store.supabase.rpc(
                "append_director_mission_event_with_task_sync",
                {"p_event": params, "p_task_sync": safe(dict(event.task_sync)) if event.task_sync else None},
            ).execute(),
        )
        return self._payload(response)

    async def admit_worker_wave(
        self, *, workspace_id: str, mission_id: str, idempotency_key: str,
        request_fingerprint: str, correlation_id: str, agents: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        """Atomically reserve a bounded wave of already-spawned advisory agents."""
        if not workspace_id or not mission_id or not correlation_id:
            raise ValueError("worker_wave_scope_and_correlation_required")
        if not idempotency_key or len(idempotency_key) > 120:
            raise ValueError("worker_wave_idempotency_key_invalid")
        if len(request_fingerprint) != 64:
            raise ValueError("worker_wave_fingerprint_must_be_sha256_hex")
        if not 1 <= len(agents) <= 4:
            raise ValueError("worker_wave_agent_count_out_of_range")
        params = {
            "p_workspace_id": workspace_id,
            "p_mission_id": mission_id,
            "p_idempotency_key": idempotency_key,
            "p_request_fingerprint": request_fingerprint,
            "p_correlation_id": correlation_id,
            "p_agents": safe(list(agents)),
        }
        response = await self._execute(
            "admit durable Director worker wave",
            lambda: self._store.supabase.rpc("admit_director_worker_wave", params).execute(),
        )
        payload = self._payload(response)
        if not payload or not payload.get("wave_id"):
            raise MissionRuntimeStoreError("worker_wave_admission_unacknowledged")
        return payload

    async def claim_worker_wave_agent(
        self, *, workspace_id: str, mission_id: str, wave_id: str, agent_id: str,
    ) -> dict[str, Any]:
        params = {
            "p_workspace_id": workspace_id, "p_mission_id": mission_id,
            "p_wave_id": wave_id, "p_agent_id": agent_id,
        }
        response = await self._execute(
            "claim durable Director worker wave agent",
            lambda: self._store.supabase.rpc("claim_director_worker_wave_agent", params).execute(),
        )
        payload = self._payload(response)
        if payload is None:
            raise MissionRuntimeStoreError("worker_wave_agent_claim_unacknowledged")
        return payload

    async def finish_worker_wave_agent(
        self, *, workspace_id: str, mission_id: str, wave_id: str, agent_id: str,
        status: str, result_summary: Mapping[str, Any] | None = None,
        stop_reason: str | None = None,
    ) -> dict[str, Any]:
        if status not in {"completed", "failed", "outcome_unknown"}:
            raise ValueError("worker_wave_agent_terminal_status_invalid")
        params = {
            "p_workspace_id": workspace_id, "p_mission_id": mission_id,
            "p_wave_id": wave_id, "p_agent_id": agent_id, "p_status": status,
            "p_result_summary": safe(dict(result_summary or {})),
            "p_stop_reason": str(stop_reason)[:500] if stop_reason else None,
        }
        response = await self._execute(
            "finish durable Director worker wave agent",
            lambda: self._store.supabase.rpc("finish_director_worker_wave_agent", params).execute(),
        )
        payload = self._payload(response)
        if payload is None:
            raise MissionRuntimeStoreError("worker_wave_agent_finish_unacknowledged")
        return payload

    async def finalize_worker_wave(
        self, *, workspace_id: str, mission_id: str, wave_id: str,
        result_summary: Mapping[str, Any] | None = None, stop_reason: str | None = None,
    ) -> dict[str, Any]:
        params = {
            "p_workspace_id": workspace_id, "p_mission_id": mission_id,
            "p_wave_id": wave_id, "p_result_summary": safe(dict(result_summary or {})),
            "p_stop_reason": str(stop_reason)[:500] if stop_reason else None,
        }
        response = await self._execute(
            "finalize durable Director worker wave",
            lambda: self._store.supabase.rpc("finalize_director_worker_wave", params).execute(),
        )
        payload = self._payload(response)
        if payload is None:
            raise MissionRuntimeStoreError("worker_wave_finalize_unacknowledged")
        return payload

    async def reconcile_worker_wave(
        self, *, workspace_id: str, mission_id: str, wave_id: str,
    ) -> dict[str, Any]:
        """Close only expired waves whose remaining agents are provably undispatched.

        Possible adapter invocations remain held for operator reconciliation;
        this operation never retries or cancels adapter work.
        """
        if not workspace_id or not mission_id or not wave_id:
            raise ValueError("worker_wave_reconciliation_identity_required")
        params = {
            "p_workspace_id": workspace_id,
            "p_mission_id": mission_id,
            "p_wave_id": wave_id,
        }
        response = await self._execute(
            "reconcile expired Director worker wave",
            lambda: self._store.supabase.rpc(
                "reconcile_director_worker_wave", params
            ).execute(),
        )
        payload = self._payload(response)
        if payload is None:
            raise MissionRuntimeStoreError("worker_wave_reconciliation_unacknowledged")
        return payload

    async def reconcile_worker_wave_audited(
        self, *, workspace_id: str, mission_id: str, wave_id: str,
        expected_version: int, idempotency_key: str, request_fingerprint: str,
        actor_id: str, correlation_id: str, reason: str,
    ) -> dict[str, Any]:
        """Atomically journal an operator reconciliation request with wave recovery."""
        if not all(str(value or "").strip() for value in (
            workspace_id, mission_id, wave_id, idempotency_key, actor_id,
            correlation_id, reason,
        )):
            raise ValueError("worker_wave_audited_reconciliation_identity_required")
        if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 0:
            raise ValueError("worker_wave_audited_reconciliation_version_invalid")
        if len(idempotency_key) > 160 or len(actor_id) > 128 or len(correlation_id) > 128 or len(reason) > 1000:
            raise ValueError("worker_wave_audited_reconciliation_field_too_long")
        if len(request_fingerprint) != 64 or any(ch not in "0123456789abcdef" for ch in request_fingerprint):
            raise ValueError("worker_wave_audited_reconciliation_fingerprint_invalid")
        params = {
            "p_workspace_id": workspace_id,
            "p_mission_id": mission_id,
            "p_wave_id": wave_id,
            "p_expected_version": expected_version,
            "p_idempotency_key": idempotency_key,
            "p_request_fingerprint": request_fingerprint,
            "p_actor_id": actor_id,
            "p_correlation_id": correlation_id,
            "p_reason": reason[:1000],
        }
        response = await self._execute(
            "audit and reconcile expired Director worker wave",
            lambda: self._store.supabase.rpc(
                "reconcile_director_worker_wave_audited", params
            ).execute(),
        )
        payload = self._payload(response)
        if payload is None:
            raise MissionRuntimeStoreError("worker_wave_audited_reconciliation_unacknowledged")
        return payload

    async def assess_stale_worker_waves(
        self, *, workspace_id: str, mission_id: str | None = None, limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Read-only assessment of expired worker-wave leases; never redispatches."""
        if not str(workspace_id or "").strip():
            raise ValueError("workspace_id_required_for_worker_wave_recovery")
        if not 1 <= int(limit) <= 100:
            raise ValueError("worker_wave_recovery_limit_out_of_range")
        cutoff = datetime.now(timezone.utc).isoformat()
        query = (
            self._store.supabase.table("director_worker_waves")
            .select("*")
            .eq("workspace_id", workspace_id)
            .in_("status", ["admitted", "running", "cancel_requested", "needs_reconciliation"])
            .lt("lease_expires_at", cutoff)
            .order("lease_expires_at")
            .limit(int(limit))
        )
        if mission_id:
            query = query.eq("mission_id", mission_id)
        response = await self._execute(
            "assess stale Director worker waves", lambda: query.execute()
        )
        waves = getattr(response, "data", None) or []
        assessments: list[dict[str, Any]] = []
        for row in waves:
            wave = dict(row)
            agent_query = (
                self._store.supabase.table("director_worker_wave_agents")
                .select("*")
                .eq("mission_id", str(wave["mission_id"]))
                .eq("wave_id", str(wave["wave_id"]))
                .order("created_at")
            )
            agent_response = await self._execute(
                "read stale Director worker wave agents", lambda q=agent_query: q.execute()
            )
            agents = [dict(item) for item in (getattr(agent_response, "data", None) or [])]
            statuses = {str(item.get("status") or "") for item in agents}
            if statuses & {"dispatching", "running"}:
                classification = "outcome_unknown"
            elif "outcome_unknown" in statuses:
                classification = "outcome_unknown"
            elif "reserved" in statuses:
                classification = (
                    "partial_not_dispatched"
                    if statuses & {"completed", "failed"}
                    else "not_dispatched"
                )
            else:
                classification = "review_required"
            wave["agents"] = agents
            wave["recovery_classification"] = classification
            wave["automatic_retry_permitted"] = False
            assessments.append(wave)
        return assessments

    async def find_worker_wave_by_idempotency_key(
        self, *, workspace_id: str, mission_id: str, idempotency_key: str,
    ) -> dict[str, Any] | None:
        """Read an existing wave receipt before running new-wave preflight checks."""
        if not all(str(value or "").strip() for value in (
            workspace_id, mission_id, idempotency_key,
        )):
            raise ValueError("worker_wave_replay_lookup_identity_required")
        query = (
            self._store.supabase.table("director_worker_waves")
            .select("wave_id,mission_id,workspace_id,status,request_fingerprint")
            .eq("workspace_id", workspace_id)
            .eq("mission_id", mission_id)
            .eq("idempotency_key", idempotency_key)
            .limit(1)
        )
        response = await self._execute(
            "read Director worker wave by idempotency key", lambda: query.execute()
        )
        rows = getattr(response, "data", None) or []
        return dict(rows[0]) if rows else None

    async def list_worker_waves(
        self, *, workspace_id: str, mission_id: str, limit: int = 25,
    ) -> list[dict[str, Any]]:
        """List wave metadata for one trusted workspace/mission without exposing request payloads."""
        if not str(workspace_id or "").strip() or not str(mission_id or "").strip():
            raise ValueError("worker_wave_list_scope_required")
        if not 1 <= int(limit) <= 100:
            raise ValueError("worker_wave_list_limit_out_of_range")
        query = (
            self._store.supabase.table("director_worker_waves")
            .select("wave_id,mission_id,workspace_id,status,selected_agent_ids,estimated_tokens,result_summary,stop_reason,created_at,updated_at,lease_expires_at")
            .eq("workspace_id", workspace_id)
            .eq("mission_id", mission_id)
            .order("updated_at", desc=True)
            .limit(int(limit))
        )
        response = await self._execute(
            "list scoped Director worker waves", lambda: query.execute()
        )
        return [dict(row) for row in (getattr(response, "data", None) or [])]

    async def list_preinvoke_failed_worker_wave_agents(
        self,
        *,
        workspace_id: str,
        mission_id: str,
        limit_waves: int = 30,
        limit_agents: int = 100,
    ) -> list[dict[str, Any]]:
        """Read failed worker-agent receipts from recent terminal mission waves.

        The wave IDs are first selected through the workspace+mission-scoped
        parent table; the child query is then bounded to those exact IDs. This
        avoids one HTTP request per wave during Director swarm assessment.
        """
        if not str(workspace_id or "").strip() or not str(mission_id or "").strip():
            raise ValueError("preinvoke_worker_agent_list_scope_required")
        if not 1 <= int(limit_waves) <= 50 or not 1 <= int(limit_agents) <= 200:
            raise ValueError("preinvoke_worker_agent_list_limit_out_of_range")
        wave_query = (
            self._store.supabase.table("director_worker_waves")
            .select("wave_id")
            .eq("workspace_id", workspace_id)
            .eq("mission_id", mission_id)
            .in_("status", ["failed", "partial", "completed", "needs_reconciliation"])
            .order("updated_at", desc=True)
            .limit(int(limit_waves))
        )
        wave_response = await self._execute(
            "list terminal scoped Director waves for pre-invocation sync",
            lambda: wave_query.execute(),
        )
        wave_ids = [
            str(row.get("wave_id") or "").strip()
            for row in (getattr(wave_response, "data", None) or [])
            if isinstance(row, Mapping) and str(row.get("wave_id") or "").strip()
        ]
        if not wave_ids:
            return []
        agent_query = (
            self._store.supabase.table("director_worker_wave_agents")
            .select("wave_id,mission_id,agent_id,status,result_summary,stop_reason,created_at,updated_at")
            .eq("mission_id", mission_id)
            .in_("wave_id", wave_ids)
            .eq("status", "failed")
            .order("created_at")
            .limit(int(limit_agents))
        )
        agent_response = await self._execute(
            "list failed Director worker-wave agents for pre-invocation sync",
            lambda: agent_query.execute(),
        )
        return [
            dict(row)
            for row in (getattr(agent_response, "data", None) or [])
            if isinstance(row, Mapping)
        ]

    async def list_workspace_worker_waves(
        self, *, workspace_id: str, limit: int = 100,
    ) -> dict[str, Any]:
        """Bounded, workspace-scoped wave rows for dispatch SLO projection.

        Returns metadata only (no request payloads or agent bodies), newest
        first. One extra row is read so truncation is reported honestly.
        """
        if not str(workspace_id or "").strip():
            raise ValueError("workspace_id_required_for_worker_wave_read")
        if not 1 <= int(limit) <= 200:
            raise ValueError("worker_wave_read_limit_out_of_range")
        query = (
            self._store.supabase.table("director_worker_waves")
            .select(
                "wave_id,mission_id,status,result_summary,stop_reason,"
                "created_at,updated_at,lease_expires_at"
            )
            .eq("workspace_id", workspace_id)
            .order("created_at", desc=True)
            .order("wave_id", desc=True)
            .range(0, int(limit))
        )
        response = await self._execute(
            "list scoped Director worker waves for dispatch SLO",
            lambda: query.execute(),
        )
        rows = [dict(row) for row in (getattr(response, "data", None) or [])]
        has_more = len(rows) > int(limit)
        return {
            "waves": rows[:int(limit)],
            "limit": int(limit),
            "has_more": has_more,
        }

    async def get_worker_wave(
        self, *, workspace_id: str, mission_id: str, wave_id: str,
    ) -> dict[str, Any] | None:
        """Read one wave and its bounded agent records, scoped through the owning mission."""
        if not all(str(value or "").strip() for value in (workspace_id, mission_id, wave_id)):
            raise ValueError("worker_wave_detail_scope_required")
        query = (
            self._store.supabase.table("director_worker_waves")
            .select("wave_id,mission_id,workspace_id,status,request_fingerprint,selected_agent_ids,estimated_tokens,result_summary,stop_reason,created_at,updated_at,lease_expires_at")
            .eq("workspace_id", workspace_id)
            .eq("mission_id", mission_id)
            .eq("wave_id", wave_id)
            .limit(1)
        )
        response = await self._execute(
            "read scoped Director worker wave", lambda: query.execute()
        )
        rows = getattr(response, "data", None) or []
        if not rows:
            return None
        wave = dict(rows[0])
        agent_query = (
            self._store.supabase.table("director_worker_wave_agents")
            .select("wave_id,mission_id,agent_id,task_id,engine_id,capability,objective_sha256,input_sha256,estimated_tokens,status,result_summary,stop_reason,claimed_at,finished_at,created_at,updated_at")
            .eq("mission_id", mission_id)
            .eq("wave_id", wave_id)
            .order("created_at")
            .limit(4)
        )
        agent_response = await self._execute(
            "read scoped Director worker-wave agents", lambda: agent_query.execute()
        )
        wave["agents"] = [dict(item) for item in (getattr(agent_response, "data", None) or [])]
        return wave

    async def approve_workspace_task_atomic(
        self,
        *,
        event: MissionEventWrite,
        task_id: str,
        approved_by: str,
        approved_at: str,
    ) -> dict[str, Any] | None:
        """Commit operator approval provenance and its mission event atomically."""
        if event.scope_type != "workspace" or event.event_type != "task.approved":
            raise ValueError("atomic_task_approval_requires_workspace_task_approved_event")
        if event.actor_type != "operator" or event.actor_id != approved_by or event.task_id != task_id:
            raise ValueError("atomic_task_approval_actor_or_task_mismatch")
        params = {
            "p_event": {
                "p_scope_type": event.scope_type,
                "p_workspace_id": event.workspace_id,
                "p_mission_id": event.mission_id,
                "p_expected_version": event.expected_version,
                "p_idempotency_key": event.idempotency_key,
                "p_request_fingerprint": event.request_fingerprint,
                "p_event_type": event.event_type,
                "p_actor_type": event.actor_type,
                "p_actor_id": event.actor_id,
                "p_recipient_type": event.recipient_type,
                "p_recipient_id": event.recipient_id,
                "p_task_id": event.task_id,
                "p_message_id": event.message_id,
                "p_thread_id": event.thread_id,
                "p_round_number": event.round_number,
                "p_correlation_id": event.correlation_id,
                "p_payload": safe(dict(event.payload)),
                "p_evidence_refs": safe(list(event.evidence_refs)),
                "p_status": event.status,
                "p_phase": event.phase,
                "p_state_snapshot": safe(dict(event.state_snapshot)),
            },
            "p_task_approval": {
                "task_id": task_id,
                "approved_by": approved_by,
                "approved_at": approved_at,
            },
        }
        response = await self._execute(
            "atomically approve Director mission task",
            lambda: self._store.supabase.rpc(
                "approve_director_mission_task_atomic", params
            ).execute(),
        )
        return self._payload(response)

    async def get_mission(
        self, *, mission_id: str, scope_type: str, workspace_id: str | None = None
    ) -> dict[str, Any] | None:
        query = self._store.supabase.table("director_missions").select("*")
        query = query.eq("mission_id", mission_id).eq("scope_type", scope_type)
        if scope_type == "workspace":
            if not workspace_id:
                raise ValueError("workspace_id_required_for_mission_read")
            query = query.eq("workspace_id", workspace_id)
        elif scope_type == "platform":
            if workspace_id is not None:
                raise ValueError("platform_mission_read_cannot_include_workspace_id")
            query = query.is_("workspace_id", "null")
        else:
            raise ValueError("invalid_mission_scope_type")
        response = await self._execute(
            "read Director mission aggregate",
            lambda: query.limit(1).execute(),
        )
        rows = getattr(response, "data", None) or []
        return dict(rows[0]) if rows else None

    async def list_workspace_missions(
        self, *, workspace_id: str, limit: int = 25, offset: int = 0
    ) -> dict[str, Any]:
        """List durable missions in one trusted workspace, newest activity first."""
        if not str(workspace_id or "").strip():
            raise ValueError("workspace_id_required_for_mission_list")
        if not 1 <= int(limit) <= 100:
            raise ValueError("workspace_mission_list_limit_out_of_range")
        if not 0 <= int(offset) <= 100_000:
            raise ValueError("workspace_mission_list_offset_out_of_range")
        query = (
            self._store.supabase.table("director_missions")
            .select(
                "mission_id,scope_type,workspace_id,plan_id,workspace_plan_id,task_ids,"
                "status,phase,version,created_at,updated_at"
            )
            .eq("scope_type", "workspace")
            .eq("workspace_id", workspace_id)
            .order("updated_at", desc=True)
            .order("mission_id", desc=True)
            # PostgREST range end is inclusive; one extra row detects another page.
            .range(int(offset), int(offset) + int(limit))
        )
        response = await self._execute(
            "list Director missions for trusted workspace",
            lambda: query.execute(),
        )
        rows = [dict(row) for row in (getattr(response, "data", None) or [])]
        has_more = len(rows) > int(limit)
        return {
            "missions": rows[:int(limit)],
            "limit": int(limit),
            "offset": int(offset),
            "has_more": has_more,
            "next_offset": int(offset) + int(limit) if has_more else None,
        }

    async def list_platform_incident_missions(
        self, *, limit: int = 25, offset: int = 0
    ) -> dict[str, Any]:
        """List platform-scoped incident investigations from their typed mission aggregate."""
        if not 1 <= int(limit) <= 100:
            raise ValueError("platform_incident_list_limit_out_of_range")
        if not 0 <= int(offset) <= 100_000:
            raise ValueError("platform_incident_list_offset_out_of_range")
        query = (
            self._store.supabase.table("director_missions")
            .select(
                "mission_id,scope_type,workspace_id,task_ids,status,phase,version,"
                "created_at,updated_at,state_snapshot"
            )
            .eq("scope_type", "platform")
            .is_("workspace_id", "null")
            .eq("state_snapshot->>mission_type", "platform_incident_investigation")
            .order("updated_at", desc=True)
            .order("mission_id", desc=True)
            .range(int(offset), int(offset) + int(limit))
        )
        response = await self._execute(
            "list platform incident investigation aggregates",
            lambda: query.execute(),
        )
        rows = [dict(row) for row in (getattr(response, "data", None) or [])]
        has_more = len(rows) > int(limit)
        incidents = []
        for row in rows[:int(limit)]:
            state = row.get("state_snapshot")
            if not isinstance(state, Mapping) or state.get("mission_type") != "platform_incident_investigation":
                continue
            incident = state.get("incident")
            incident = incident if isinstance(incident, Mapping) else {}
            incidents.append({
                "mission_id": row.get("mission_id"),
                "incident_id": incident.get("incident_id"),
                "incident": dict(incident),
                "status": row.get("status"),
                "phase": row.get("phase"),
                "version": row.get("version"),
                "task_count": len(row.get("task_ids") or []),
                "created_at": row.get("created_at"),
                "updated_at": row.get("updated_at"),
                "execution_authority": "none",
                "automatic_remediation_allowed": False,
            })
        return {
            "incidents": incidents,
            "limit": int(limit),
            "offset": int(offset),
            "has_more": has_more,
            "next_offset": int(offset) + int(limit) if has_more else None,
            "read_only": True,
            "execution_authority_granted": False,
        }

    async def get_workspace_mission_plan(
        self, *, workspace_id: str, plan_id: str
    ) -> dict[str, Any] | None:
        """Read one immutable workspace plan using both ownership keys."""
        if not str(workspace_id or "").strip() or not str(plan_id or "").strip():
            raise ValueError("workspace_mission_plan_identity_required")
        query = (
            self._store.supabase.table("director_workspace_mission_plans")
            .select("workspace_id,plan_id,plan_fingerprint,plan_payload,schema_version,objective")
            .eq("workspace_id", workspace_id)
            .eq("plan_id", plan_id)
        )
        response = await self._execute(
            "read immutable workspace Director mission plan",
            lambda: query.limit(1).execute(),
        )
        rows = getattr(response, "data", None) or []
        if not rows:
            return None
        row = dict(rows[0])
        payload = row.get("plan_payload")
        if isinstance(payload, str):
            import json
            try:
                payload = json.loads(payload)
            except (TypeError, ValueError):
                return None
        if not isinstance(payload, dict):
            return None
        if (
            row.get("workspace_id") != workspace_id
            or row.get("schema_version") != "kdo.director.workspace-mission-plan.v1"
            or payload.get("workspace_id") != workspace_id
            or payload.get("plan_fingerprint") != row.get("plan_fingerprint")
        ):
            return None
        row["plan_payload"] = payload
        return row

    async def get_source_automation_job(
        self,
        *,
        automation_job_id: str,
        workspace_id: str,
        brand_id: str,
        idempotency_key: str,
    ) -> dict[str, Any] | None:
        """Read one scheduled source job by its complete tenant/slot identity."""
        identity = {
            "id": automation_job_id,
            "workspace_id": workspace_id,
            "brand_id": brand_id,
            "idempotency_key": idempotency_key,
        }
        if any(not isinstance(value, str) or not value.strip() for value in identity.values()):
            raise ValueError("source_automation_job_identity_required")
        query = self._store.supabase.table("automation_jobs").select(
            "id,job_id,workspace_id,brand_id,idempotency_key,status,platform_post_id,result,updated_at"
        )
        for field, value in identity.items():
            query = query.eq(field, value)
        response = await self._execute(
            "read exact scheduled source automation job",
            lambda: query.limit(1).execute(),
        )
        rows = getattr(response, "data", None) or []
        if not rows:
            return None
        row = dict(rows[0])
        if any(row.get(field) != value for field, value in identity.items()):
            return None
        result = row.get("result")
        if isinstance(result, str):
            import json
            try:
                result = json.loads(result)
            except (TypeError, ValueError):
                result = None
        if not isinstance(result, dict):
            result = None
        return {
            "id": row.get("id"),
            "job_id": row.get("job_id"),
            "status": row.get("status"),
            "platform_post_id": row.get("platform_post_id"),
            "result": result,
            "updated_at": row.get("updated_at"),
        }

    async def get_workspace_task(
        self, *, task_id: str, workspace_id: str, mission_id: str
    ) -> dict[str, Any] | None:
        """Read a canonical task only when its workspace and mission match."""
        query = (
            self._store.supabase.table("director_tasks").select("*")
            .eq("id", task_id)
            .eq("workspace_id", workspace_id)
            .eq("scope_type", "workspace")
        )
        response = await self._execute(
            "read canonical Director workspace task",
            lambda: query.limit(1).execute(),
        )
        rows = getattr(response, "data", None) or []
        if not rows:
            return None
        row = dict(rows[0])
        payload = row.get("payload") or {}
        if isinstance(payload, str):
            import json
            try:
                payload = json.loads(payload)
            except (TypeError, ValueError):
                return None
        if not isinstance(payload, dict):
            return None
        if (
            row.get("workspace_id") != workspace_id
            or row.get("scope_type") != "workspace"
            or payload.get("workspace_id") != workspace_id
            or payload.get("scope_type") != "workspace"
            or payload.get("mission_id") != mission_id
            or payload.get("status") != row.get("status")
        ):
            return None
        row["payload"] = payload
        return row

    async def find_event_by_message_id(
        self,
        *,
        mission_id: str,
        scope_type: str,
        workspace_id: str | None,
        event_type: str,
        message_id: str,
    ) -> dict[str, Any] | None:
        """Find the latest durable event for a message identity within one mission."""
        if not all(str(value or "").strip() for value in (mission_id, event_type, message_id)):
            raise ValueError("mission_message_event_lookup_identity_required")
        query = self._store.supabase.table("director_mission_events").select("*")
        query = (
            query.eq("mission_id", mission_id)
            .eq("scope_type", scope_type)
            .eq("event_type", event_type)
            .eq("message_id", message_id)
        )
        if scope_type == "workspace":
            if not workspace_id:
                raise ValueError("workspace_id_required_for_mission_event_lookup")
            query = query.eq("workspace_id", workspace_id)
        elif scope_type == "platform":
            if workspace_id is not None:
                raise ValueError("platform_mission_event_lookup_cannot_include_workspace_id")
            query = query.is_("workspace_id", "null")
        else:
            raise ValueError("invalid_mission_scope_type")
        response = await self._execute(
            "find Director mission event by message identity",
            lambda: query.order("sequence_number", desc=True).limit(1).execute(),
        )
        rows = getattr(response, "data", None) or []
        return dict(rows[0]) if rows else None

    async def find_event(
        self,
        *,
        mission_id: str,
        scope_type: str,
        workspace_id: str | None,
        idempotency_key: str,
        event_type: str,
        task_id: str,
    ) -> dict[str, Any] | None:
        """Find one durable event by its scoped idempotency identity."""
        if not all(str(value or "").strip() for value in (mission_id, idempotency_key, event_type, task_id)):
            raise ValueError("mission_event_lookup_identity_required")
        query = self._store.supabase.table("director_mission_events").select("*")
        query = (
            query.eq("mission_id", mission_id)
            .eq("scope_type", scope_type)
            .eq("idempotency_key", idempotency_key)
            .eq("event_type", event_type)
            .eq("task_id", task_id)
        )
        if scope_type == "workspace":
            if not workspace_id:
                raise ValueError("workspace_id_required_for_mission_event_lookup")
            query = query.eq("workspace_id", workspace_id)
        elif scope_type == "platform":
            if workspace_id is not None:
                raise ValueError("platform_mission_event_lookup_cannot_include_workspace_id")
            query = query.is_("workspace_id", "null")
        else:
            raise ValueError("invalid_mission_scope_type")
        response = await self._execute(
            "find Director mission event by idempotency identity",
            lambda: query.limit(1).execute(),
        )
        rows = getattr(response, "data", None) or []
        return dict(rows[0]) if rows else None

    def _scoped_event_query(
        self, *, mission_id: str, scope_type: str, workspace_id: str | None
    ):
        query = self._store.supabase.table("director_mission_events").select("*")
        query = query.eq("mission_id", mission_id).eq("scope_type", scope_type)
        if scope_type == "workspace":
            if not workspace_id:
                raise ValueError("workspace_id_required_for_mission_event_read")
            query = query.eq("workspace_id", workspace_id)
        elif scope_type == "platform":
            if workspace_id is not None:
                raise ValueError("platform_mission_event_read_cannot_include_workspace_id")
            query = query.is_("workspace_id", "null")
        else:
            raise ValueError("invalid_mission_scope_type")
        return query

    async def list_events(
        self,
        *,
        mission_id: str,
        scope_type: str,
        workspace_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if not 1 <= int(limit) <= self.MAX_EVENT_READ_LIMIT:
            raise ValueError("mission_event_read_limit_out_of_range")
        query = self._scoped_event_query(
            mission_id=mission_id, scope_type=scope_type, workspace_id=workspace_id
        )
        response = await self._execute(
            "read Director mission event timeline",
            lambda: query.order("sequence_number", desc=False).limit(int(limit)).execute(),
        )
        return [dict(row) for row in (getattr(response, "data", None) or [])]

    async def list_events_page(
        self,
        *,
        mission_id: str,
        scope_type: str,
        workspace_id: str | None = None,
        after_sequence: int | None = None,
        limit: int = MAX_EVENT_READ_LIMIT,
    ) -> list[dict[str, Any]]:
        """Read one ascending page of a mission journal, keyed on sequence_number.

        Callers that need the whole history must keep paging until a short page
        is returned; this method never claims a page is the end of history.
        """
        if not 1 <= int(limit) <= self.MAX_EVENT_READ_LIMIT:
            raise ValueError("mission_event_page_limit_out_of_range")
        if after_sequence is not None and (
            isinstance(after_sequence, bool)
            or not isinstance(after_sequence, int)
            or after_sequence < 0
        ):
            raise ValueError("mission_event_page_cursor_invalid")
        query = self._scoped_event_query(
            mission_id=mission_id, scope_type=scope_type, workspace_id=workspace_id
        )
        if after_sequence is not None:
            query = query.gt("sequence_number", int(after_sequence))
        response = await self._execute(
            "read Director mission event history page",
            lambda: query.order("sequence_number", desc=False).limit(int(limit)).execute(),
        )
        return [dict(row) for row in (getattr(response, "data", None) or [])]

    # --- bounded adaptive swarm colony -------------------------------------
    #
    # The colony coordinates HOW an already-admitted mission is executed. These
    # methods never admit a mission, grant capability, approve or verify work.
    # Every write goes through a service-role-only RPC that validates workspace
    # and mission scope transactionally; reads are explicitly mission-scoped.

    @staticmethod
    def _require_colony_scope(workspace_id: str, mission_id: str) -> tuple[str, str]:
        workspace = str(workspace_id or "").strip()
        mission = str(mission_id or "").strip()
        if not 1 <= len(workspace) <= 128 or not 1 <= len(mission) <= 128:
            raise ValueError("colony_workspace_mission_scope_required")
        return workspace, mission

    @staticmethod
    def _require_sha256(value: str, *, name: str) -> str:
        text = str(value or "")
        if len(text) != 64 or any(ch not in "0123456789abcdef" for ch in text):
            raise ValueError(f"colony_{name}_must_be_sha256_hex")
        return text

    async def read_colony_board(
        self, *, workspace_id: str, mission_id: str, limit: int = 50,
    ) -> dict[str, Any]:
        """Read the mission-scoped blackboard, signals and active work claims."""
        workspace, mission = self._require_colony_scope(workspace_id, mission_id)
        if not 1 <= int(limit) <= 200:
            raise ValueError("colony_board_limit_out_of_range")

        artifact_query = (
            self._store.supabase.table("director_colony_blackboard")
            .select(
                "entry_id,mission_id,workspace_id,kind,author_role,author_agent_id,"
                "task_id,version,content_ref,content_summary,content_digest,"
                "supersedes,provenance,created_at"
            )
            .eq("workspace_id", workspace)
            .eq("mission_id", mission)
            .order("created_at", desc=True)
            .limit(int(limit))
        )
        signal_query = (
            self._store.supabase.table("director_colony_signals")
            .select(
                "signal_id,mission_id,workspace_id,kind,task_id,author_role,"
                "author_agent_id,summary,resolves_signal_id,evidence_ref,created_at"
            )
            .eq("workspace_id", workspace)
            .eq("mission_id", mission)
            .order("created_at", desc=True)
            .limit(int(limit))
        )
        claim_query = (
            self._store.supabase.table("director_colony_claims")
            .select(
                "claim_id,mission_id,workspace_id,task_id,work_key,owner_id,"
                "attempt_id,status,lease_expires_at,created_at,updated_at"
            )
            .eq("workspace_id", workspace)
            .eq("mission_id", mission)
            .eq("status", "active")
            .order("created_at", desc=True)
            .limit(int(limit))
        )

        artifacts = await self._execute(
            "read Director colony blackboard", lambda: artifact_query.execute()
        )
        signals = await self._execute(
            "read Director colony signals", lambda: signal_query.execute()
        )
        claims = await self._execute(
            "read Director colony claims", lambda: claim_query.execute()
        )
        return {
            "workspace_id": workspace,
            "mission_id": mission,
            "artifacts": [dict(row) for row in (getattr(artifacts, "data", None) or [])],
            "signals": [dict(row) for row in (getattr(signals, "data", None) or [])],
            "claims": [dict(row) for row in (getattr(claims, "data", None) or [])],
        }

    async def read_colony_artifact_stream(
        self,
        *,
        workspace_id: str,
        mission_id: str,
        kind: str,
        author_role: str,
        task_id: str,
    ) -> dict[str, Any]:
        """Read one artifact stream's current maximum version.

        The mission board snapshot is capped at the newest rows, so it cannot
        allocate a version for a stream whose latest artifact has aged out of
        the window. This is a targeted, index-backed read (the stream-version
        unique index) that returns at most one row.
        """
        workspace, mission = self._require_colony_scope(workspace_id, mission_id)
        kind_value = str(kind or "").strip().lower()
        if kind_value not in {
            "draft", "critique", "finding", "revision", "verdict", "source",
        }:
            raise ValueError("colony_artifact_kind_unsupported")
        role = str(author_role or "").strip()
        if not 1 <= len(role) <= 128:
            raise ValueError("colony_artifact_author_role_invalid")
        task = str(task_id or "").strip()
        if not 1 <= len(task) <= 128:
            raise ValueError("colony_artifact_task_id_invalid")
        query = (
            self._store.supabase.table("director_colony_blackboard")
            .select("version")
            .eq("workspace_id", workspace)
            .eq("mission_id", mission)
            .eq("kind", kind_value)
            .eq("author_role", role)
            .eq("task_id", task)
            .order("version", desc=True)
            .limit(1)
        )
        response = await self._execute(
            "read Director colony artifact stream version", lambda: query.execute()
        )
        rows = getattr(response, "data", None) or []
        max_version = 0
        if rows:
            try:
                max_version = int(rows[0].get("version") or 0)
            except (TypeError, ValueError) as exc:
                raise MissionRuntimeStoreError(
                    "colony_artifact_stream_version_invalid"
                ) from exc
        return {
            "workspace_id": workspace,
            "mission_id": mission,
            "kind": kind_value,
            "author_role": role,
            "task_id": task,
            "max_version": max_version,
        }

    async def read_colony_artifact(
        self, *, workspace_id: str, mission_id: str, entry_id: str,
    ) -> dict[str, Any] | None:
        """Targeted read of one artifact by id, scoped to workspace and mission."""
        workspace, mission = self._require_colony_scope(workspace_id, mission_id)
        entry = self._require_sha256(entry_id, name="entry_id")
        query = (
            self._store.supabase.table("director_colony_blackboard")
            .select(
                "entry_id,mission_id,workspace_id,kind,author_role,author_agent_id,"
                "task_id,version,content_ref,content_summary,content_digest,"
                "supersedes,provenance,created_at"
            )
            .eq("workspace_id", workspace)
            .eq("mission_id", mission)
            .eq("entry_id", entry)
            .limit(1)
        )
        response = await self._execute(
            "read Director colony artifact", lambda: query.execute()
        )
        rows = getattr(response, "data", None) or []
        return dict(rows[0]) if rows else None

    async def publish_colony_artifact(
        self,
        *,
        workspace_id: str,
        mission_id: str,
        entry_id: str,
        kind: str,
        author_role: str,
        task_id: str,
        version: int,
        content_ref: str,
        content_summary: str,
        content_digest: str,
        supersedes: str = "",
        provenance: Sequence[str] = (),
        author_agent_id: str = "",
    ) -> dict[str, Any]:
        workspace, mission = self._require_colony_scope(workspace_id, mission_id)
        entry = self._require_sha256(entry_id, name="entry_id")
        digest = self._require_sha256(content_digest, name="content_digest")
        if kind not in {"draft", "critique", "finding", "revision", "verdict", "source"}:
            raise ValueError("colony_artifact_kind_unsupported")
        if not str(author_role or "").strip() or len(str(author_role)) > 128:
            raise ValueError("colony_artifact_author_role_invalid")
        if not str(task_id or "").strip() or len(str(task_id)) > 128:
            raise ValueError("colony_artifact_task_id_invalid")
        if isinstance(version, bool) or not isinstance(version, int) or not 1 <= version <= 1000:
            raise ValueError("colony_artifact_version_invalid")
        if len(str(content_ref or "")) > 512 or len(str(content_summary or "")) > 4000:
            raise ValueError("colony_artifact_content_too_long")
        supersedes_value = str(supersedes or "")
        if supersedes_value:
            self._require_sha256(supersedes_value, name="supersedes")
        provenance_value = [str(item)[:200] for item in (provenance or ())][:20]
        params = {
            "p_workspace_id": workspace,
            "p_mission_id": mission,
            "p_entry_id": entry,
            "p_kind": kind,
            "p_author_role": str(author_role).strip(),
            "p_author_agent_id": str(author_agent_id or "")[:128],
            "p_task_id": str(task_id).strip(),
            "p_version": version,
            "p_content_ref": str(content_ref or ""),
            "p_content_summary": str(content_summary or ""),
            "p_content_digest": digest,
            "p_supersedes": supersedes_value,
            "p_provenance": safe(provenance_value),
        }
        response = await self._execute(
            "publish Director colony artifact",
            lambda: self._store.supabase.rpc(
                "publish_director_colony_artifact", params
            ).execute(),
        )
        payload = self._payload(response)
        if payload is None:
            raise MissionRuntimeStoreError("colony_artifact_publish_unacknowledged")
        return payload

    async def publish_colony_signal(
        self,
        *,
        workspace_id: str,
        mission_id: str,
        signal_id: str,
        kind: str,
        summary: str,
        task_id: str = "",
        author_role: str = "",
        author_agent_id: str = "",
        resolves_signal_id: str = "",
        evidence_ref: str = "",
    ) -> dict[str, Any]:
        workspace, mission = self._require_colony_scope(workspace_id, mission_id)
        signal = self._require_sha256(signal_id, name="signal_id")
        if kind not in {"discovery", "blocker", "resolution"}:
            raise ValueError("colony_signal_kind_unsupported")
        summary_value = str(summary or "").strip()
        if not 1 <= len(summary_value) <= 2000:
            raise ValueError("colony_signal_summary_invalid")
        resolves = str(resolves_signal_id or "")
        if resolves:
            self._require_sha256(resolves, name="resolves_signal_id")
        if (kind == "resolution") != bool(resolves):
            raise ValueError("colony_signal_resolution_target_invalid")
        if len(str(task_id or "")) > 128 or len(str(author_role or "")) > 128:
            raise ValueError("colony_signal_scope_field_too_long")
        if len(str(author_agent_id or "")) > 128 or len(str(evidence_ref or "")) > 512:
            raise ValueError("colony_signal_scope_field_too_long")
        params = {
            "p_workspace_id": workspace,
            "p_mission_id": mission,
            "p_signal_id": signal,
            "p_kind": kind,
            "p_task_id": str(task_id or ""),
            "p_author_role": str(author_role or ""),
            "p_author_agent_id": str(author_agent_id or ""),
            "p_summary": summary_value,
            "p_resolves_signal_id": resolves,
            "p_evidence_ref": str(evidence_ref or ""),
        }
        response = await self._execute(
            "publish Director colony signal",
            lambda: self._store.supabase.rpc(
                "publish_director_colony_signal", params
            ).execute(),
        )
        payload = self._payload(response)
        if payload is None:
            raise MissionRuntimeStoreError("colony_signal_publish_unacknowledged")
        return payload

    async def claim_colony_work(
        self,
        *,
        workspace_id: str,
        mission_id: str,
        task_id: str,
        work_key: str,
        owner_id: str,
        attempt_id: str,
        lease_seconds: int = 180,
    ) -> dict[str, Any]:
        workspace, mission = self._require_colony_scope(workspace_id, mission_id)
        if not str(task_id or "").strip() or len(str(task_id)) > 128:
            raise ValueError("colony_claim_task_id_invalid")
        if not str(work_key or "").strip() or len(str(work_key)) > 300:
            raise ValueError("colony_claim_work_key_invalid")
        if not str(owner_id or "").strip() or len(str(owner_id)) > 128:
            raise ValueError("colony_claim_owner_id_invalid")
        if not str(attempt_id or "").strip() or len(str(attempt_id)) > 200:
            raise ValueError("colony_claim_attempt_id_invalid")
        if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int) or not 1 <= lease_seconds <= 900:
            raise ValueError("colony_claim_lease_invalid")
        params = {
            "p_workspace_id": workspace,
            "p_mission_id": mission,
            "p_task_id": str(task_id).strip(),
            "p_work_key": str(work_key).strip(),
            "p_owner_id": str(owner_id).strip(),
            "p_attempt_id": str(attempt_id).strip(),
            "p_lease_seconds": lease_seconds,
        }
        response = await self._execute(
            "claim Director colony work",
            lambda: self._store.supabase.rpc(
                "claim_director_colony_work", params
            ).execute(),
        )
        payload = self._payload(response)
        if payload is None:
            raise MissionRuntimeStoreError("colony_claim_unacknowledged")
        return payload

    async def renew_colony_work(
        self, *, claim_id: str, owner_id: str, lease_seconds: int = 180,
    ) -> dict[str, Any]:
        """Extend a live claim lease for its current owner only."""
        if not 1 <= len(str(claim_id or "").strip()) <= 64:
            raise ValueError("colony_claim_id_invalid")
        if not str(owner_id or "").strip() or len(str(owner_id)) > 128:
            raise ValueError("colony_claim_owner_id_invalid")
        if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int) or not 1 <= lease_seconds <= 900:
            raise ValueError("colony_claim_lease_invalid")
        response = await self._execute(
            "renew Director colony work claim",
            lambda: self._store.supabase.rpc("renew_director_colony_work", {
                "p_claim_id": claim_id,
                "p_owner_id": owner_id,
                "p_lease_seconds": lease_seconds,
            }).execute(),
        )
        payload = self._payload(response)
        if payload is None:
            raise MissionRuntimeStoreError("colony_renewal_unacknowledged")
        return payload

    async def release_colony_work(self, *, claim_id: str, owner_id: str) -> dict[str, Any]:
        if not str(claim_id or "").strip():
            raise ValueError("colony_claim_id_required")
        if not str(owner_id or "").strip() or len(str(owner_id)) > 128:
            raise ValueError("colony_claim_owner_id_invalid")
        response = await self._execute(
            "release Director colony work claim",
            lambda: self._store.supabase.rpc("release_director_colony_work", {
                "p_claim_id": claim_id,
                "p_owner_id": owner_id,
            }).execute(),
        )
        payload = self._payload(response)
        if payload is None:
            raise MissionRuntimeStoreError("colony_release_unacknowledged")
        return payload

    async def expire_colony_claims(self, *, workspace_id: str, mission_id: str) -> dict[str, Any]:
        """Mark expired claims only. This never retries or re-dispatches work."""
        workspace, mission = self._require_colony_scope(workspace_id, mission_id)
        response = await self._execute(
            "expire Director colony work claims",
            lambda: self._store.supabase.rpc("expire_director_colony_claims", {
                "p_workspace_id": workspace,
                "p_mission_id": mission,
            }).execute(),
        )
        payload = self._payload(response)
        if payload is None:
            raise MissionRuntimeStoreError("colony_expiry_unacknowledged")
        return payload

    async def assess_expired_colony_claims(
        self, *, workspace_id: str, mission_id: str | None = None, limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Read-only view of expired claims. Never authorizes automatic retry."""
        workspace = str(workspace_id or "").strip()
        if not 1 <= len(workspace) <= 128:
            raise ValueError("colony_workspace_required_for_claim_recovery")
        if not 1 <= int(limit) <= 200:
            raise ValueError("colony_claim_recovery_limit_out_of_range")
        cutoff = datetime.now(timezone.utc).isoformat()
        query = (
            self._store.supabase.table("director_colony_claims")
            .select(
                "claim_id,mission_id,workspace_id,task_id,work_key,owner_id,"
                "attempt_id,status,lease_expires_at,created_at,updated_at"
            )
            .eq("workspace_id", workspace)
            .eq("status", "active")
            .lt("lease_expires_at", cutoff)
            .order("lease_expires_at")
            .limit(int(limit))
        )
        if mission_id:
            query = query.eq("mission_id", str(mission_id))
        response = await self._execute(
            "assess expired Director colony claims", lambda: query.execute()
        )
        rows = [dict(row) for row in (getattr(response, "data", None) or [])]
        for row in rows:
            row["recovery_classification"] = "claim_expired_work_unresolved"
            row["automatic_retry_permitted"] = False
        return rows
