"""Deterministic end-to-end harness for the bounded colony wrapper.

Why this exists
---------------
A Phase-5-style harness that calls ``worker_loop.run_spawned_wave`` directly
proves the executor but skips the wrapper that actually owns durable claims,
peer-context injection, blackboard publication and replay repair. This harness
closes that proof gap: ``ColonyHarness.run_colony`` calls the real
``colony.run_coordinated_wave``.

Only two things are doubled:

* the durable colony port / worker-wave receipt store, implemented in memory
  with the same scope, idempotency, version, claim-fencing and receipt rules the
  migration RPCs enforce;
* the provider adapter, which returns a deterministic contribution instead of
  calling a model.

No database, provider, network or production resource is used.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Mapping, Sequence

from services.director.orchestration.blackboard_coordination import (
    BlackboardCoordinator,
)
from services.director.orchestration.colony import (
    MAX_PARALLEL_AGENTS,
    run_coordinated_wave,
)

DEFAULT_LEASE_SECONDS = 180
DEFAULT_TIMEOUT_SECONDS = 120.0


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def _lease_is_live(value: str, now: datetime) -> bool:
    """Mirror ``colony._claim_is_live``: an unreadable lease fails closed."""
    text = str(value or "").strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return True
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed > now


class InMemoryDurableColonyStore:
    """In-memory implementation of the durable colony + wave receipt contract.

    The rules encoded here are the ones the migration RPCs enforce: rows are
    workspace/mission scoped, artifact ids are idempotent, versions cannot gap,
    signals are content-addressed, a live claim fences another owner, and a
    release is owner-scoped.
    """

    def __init__(self) -> None:
        self.artifacts: dict[str, dict[str, Any]] = {}
        self.signals: dict[str, dict[str, Any]] = {}
        self.claims: dict[str, dict[str, Any]] = {}
        self.waves: dict[str, dict[str, Any]] = {}

        self.wave_by_key: dict[tuple[str, str, str], str] = {}
        self.artifact_calls: list[dict[str, Any]] = []
        self.signal_calls: list[dict[str, Any]] = []
        self.claim_attempts: list[dict[str, Any]] = []
        self.release_attempts: list[dict[str, Any]] = []
        self.admissions: list[dict[str, Any]] = []

        # Fault injection. Write counters fail that many calls, then recover.
        # ``fail_board_reads_after`` allows N successful reads before the next
        # read (and every later one) raises.
        self.board_read_attempts = 0
        self.fail_board_reads_after: int | None = None
        self.fail_artifact_writes = 0
        self.fail_signal_writes = 0

        # Objective and input fingerprints are projected from durable
        # wave-agent rows, matching MissionRuntimeStore.get_worker_wave.

        self._claim_counter = 0
        self._wave_counter = 0
        self._clock = 0

    # --- deterministic ordering -----------------------------------------

    def _stamp(self) -> str:
        self._clock += 1
        return f"2026-12-20T00:00:00.{self._clock:06d}+00:00"

    # --- board reads -----------------------------------------------------

    async def read_colony_board(
        self, *, workspace_id: str, mission_id: str, limit: int = 50
    ) -> Mapping[str, Any]:
        self.board_read_attempts += 1
        if (
            self.fail_board_reads_after is not None
            and self.board_read_attempts > self.fail_board_reads_after
        ):
            raise RuntimeError("simulated_board_read_failure")

        def scoped(rows: Mapping[str, dict[str, Any]]) -> list[dict[str, Any]]:
            return [
                dict(row)
                for row in rows.values()
                if row["workspace_id"] == workspace_id
                and row["mission_id"] == mission_id
            ]

        return {
            "artifacts": sorted(
                scoped(self.artifacts), key=lambda row: row["created_at"], reverse=True
            )[:limit],
            "signals": sorted(
                scoped(self.signals), key=lambda row: row["created_at"], reverse=True
            )[:limit],
            "claims": sorted(
                scoped(self.claims), key=lambda row: row["created_at"], reverse=True
            )[:limit],
        }

    # --- artifact / signal reads and writes -----------------------------

    async def read_colony_artifact_stream(
        self,
        *,
        workspace_id: str,
        mission_id: str,
        kind: str,
        author_role: str,
        task_id: str,
    ) -> Mapping[str, Any]:
        versions = [
            int(row["version"])
            for row in self.artifacts.values()
            if row["workspace_id"] == workspace_id
            and row["mission_id"] == mission_id
            and row["kind"] == kind
            and row["author_role"] == author_role
            and row["task_id"] == task_id
        ]
        return {"max_version": max(versions, default=0)}

    async def read_colony_artifact(
        self, *, workspace_id: str, mission_id: str, entry_id: str
    ) -> Mapping[str, Any] | None:
        row = self.artifacts.get(entry_id)
        if row is None:
            return None
        if (
            row["workspace_id"] != workspace_id
            or row["mission_id"] != mission_id
        ):
            return None
        return {
            "entry_id": row["entry_id"],
            "mission_id": row["mission_id"],
            "workspace_id": row["workspace_id"],
            "kind": row["kind"],
            "author_role": row["author_role"],
            "author_agent_id": row["author_agent_id"],
            "task_id": row["task_id"],
            "version": row["version"],
            "content_ref": row["content_ref"],
            "content_summary": row["content_summary"],
            "supersedes": row["supersedes"],
            "provenance": list(row["provenance"]),
            "created_at": row["created_at"],
        }

    async def publish_colony_artifact(self, **kwargs: Any) -> Mapping[str, Any]:
        self.artifact_calls.append(dict(kwargs))
        if self.fail_artifact_writes:
            self.fail_artifact_writes -= 1
            raise RuntimeError("simulated_durable_write_failure")
        if not str(kwargs.get("workspace_id") or "").strip() or not str(
            kwargs.get("mission_id") or ""
        ).strip():
            raise ValueError("colony_scope_violation")

        existing = self.artifacts.get(kwargs["entry_id"])
        if existing is not None:
            if any(
                existing[key] != kwargs[key]
                for key in (
                    "kind",
                    "author_role",
                    "task_id",
                    "version",
                    "content_digest",
                    "content_ref",
                    "content_summary",
                    "supersedes",
                )
            ):
                raise ValueError("colony_artifact_id_conflict")
            return {
                "entry_id": existing["entry_id"],
                "version": existing["version"],
                "replayed": True,
            }

        stream = [
            row
            for row in self.artifacts.values()
            if row["workspace_id"] == kwargs["workspace_id"]
            and row["mission_id"] == kwargs["mission_id"]
            and row["kind"] == kwargs["kind"]
            and row["author_role"] == kwargs["author_role"]
            and row["task_id"] == kwargs["task_id"]
        ]
        if kwargs["version"] == 1:
            if stream:
                raise ValueError("colony_artifact_version_conflict")
        elif not any(row["version"] == kwargs["version"] - 1 for row in stream):
            raise ValueError("colony_artifact_version_gap")

        if kwargs["supersedes"]:
            target = self.artifacts.get(kwargs["supersedes"])
            if target is None:
                raise ValueError("colony_artifact_supersedes_unknown")
            if (
                target["workspace_id"] != kwargs["workspace_id"]
                or target["mission_id"] != kwargs["mission_id"]
            ):
                raise ValueError("colony_artifact_supersedes_cross_scope")
            if target["task_id"] != kwargs["task_id"]:
                raise ValueError("colony_artifact_supersedes_cross_task")

        self.artifacts[kwargs["entry_id"]] = {
            "entry_id": kwargs["entry_id"],
            "mission_id": kwargs["mission_id"],
            "workspace_id": kwargs["workspace_id"],
            "kind": kwargs["kind"],
            "author_role": kwargs["author_role"],
            "author_agent_id": kwargs["author_agent_id"],
            "task_id": kwargs["task_id"],
            "version": kwargs["version"],
            "content_ref": kwargs["content_ref"],
            "content_summary": kwargs["content_summary"],
            "content_digest": kwargs["content_digest"],
            "supersedes": kwargs["supersedes"],
            "provenance": list(kwargs["provenance"]),
            "created_at": self._stamp(),
        }
        return {
            "entry_id": kwargs["entry_id"],
            "version": kwargs["version"],
            "replayed": False,
        }

    async def publish_colony_signal(self, **kwargs: Any) -> Mapping[str, Any]:
        self.signal_calls.append(dict(kwargs))
        if self.fail_signal_writes:
            self.fail_signal_writes -= 1
            raise RuntimeError("simulated_durable_write_failure")
        if not str(kwargs.get("workspace_id") or "").strip() or not str(
            kwargs.get("mission_id") or ""
        ).strip():
            raise ValueError("colony_scope_violation")

        existing = self.signals.get(kwargs["signal_id"])
        if existing is not None:
            if any(
                existing[key] != kwargs[key]
                for key in (
                    "kind", "task_id", "author_role", "author_agent_id",
                    "summary", "resolves_signal_id", "evidence_ref",
                )
            ):
                raise ValueError("colony_signal_id_conflict")
            return {"signal_id": existing["signal_id"], "replayed": True}

        if kwargs["kind"] == "resolution":
            target = self.signals.get(kwargs["resolves_signal_id"])
            if target is None or target["kind"] != "blocker":
                raise ValueError("colony_resolution_target_unknown")
            if any(
                row["kind"] == "resolution"
                and row["resolves_signal_id"] == kwargs["resolves_signal_id"]
                for row in self.signals.values()
            ):
                raise ValueError("colony_blocker_already_resolved")

        self.signals[kwargs["signal_id"]] = {
            "signal_id": kwargs["signal_id"],
            "mission_id": kwargs["mission_id"],
            "workspace_id": kwargs["workspace_id"],
            "kind": kwargs["kind"],
            "task_id": kwargs["task_id"],
            "author_role": kwargs["author_role"],
            "author_agent_id": kwargs["author_agent_id"],
            "summary": kwargs["summary"],
            "resolves_signal_id": kwargs["resolves_signal_id"],
            "evidence_ref": kwargs["evidence_ref"],
            "created_at": self._stamp(),
        }
        return {"signal_id": kwargs["signal_id"], "replayed": False}

    # --- claims ----------------------------------------------------------

    async def claim_colony_work(self, **kwargs: Any) -> Mapping[str, Any]:
        self.claim_attempts.append(dict(kwargs))
        now = datetime.now(timezone.utc)
        for claim in self.claims.values():
            if (
                claim["workspace_id"] != kwargs["workspace_id"]
                or claim["mission_id"] != kwargs["mission_id"]
                or claim["work_key"] != kwargs["work_key"]
                or claim["status"] != "active"
            ):
                continue
            if _lease_is_live(claim["lease_expires_at"], now):
                if claim["owner_id"] == kwargs["owner_id"]:
                    return {
                        "claimed": True,
                        "claim_id": claim["claim_id"],
                        "owner_id": claim["owner_id"],
                        "lease_expires_at": claim["lease_expires_at"],
                        "replayed": True,
                    }
                return {"claimed": False, "reason": "colony_work_claimed_elsewhere"}
            claim["status"] = "expired"

        self._claim_counter += 1
        claim_id = f"claim-{self._claim_counter}"
        expires = now + timedelta(seconds=int(kwargs["lease_seconds"]))
        self.claims[claim_id] = {
            "claim_id": claim_id,
            "mission_id": kwargs["mission_id"],
            "workspace_id": kwargs["workspace_id"],
            "task_id": kwargs["task_id"],
            "work_key": kwargs["work_key"],
            "owner_id": kwargs["owner_id"],
            "attempt_id": kwargs["attempt_id"],
            "lease_seconds": int(kwargs["lease_seconds"]),
            "status": "active",
            "lease_expires_at": _iso(expires),
            "created_at": self._stamp(),
        }
        return {
            "claimed": True,
            "claim_id": claim_id,
            "owner_id": kwargs["owner_id"],
            "lease_expires_at": _iso(expires),
            "replayed": False,
        }

    async def release_colony_work(self, *, claim_id: str, owner_id: str) -> Mapping[str, Any]:
        self.release_attempts.append({"claim_id": claim_id, "owner_id": owner_id})
        claim = self.claims.get(claim_id)
        if claim is None:
            return {"released": False, "reason": "claim_unknown"}
        if claim["owner_id"] != owner_id:
            return {"released": False, "reason": "claim_owner_mismatch"}
        claim["status"] = "released"
        return {"released": True}

    def active_claims(self) -> list[dict[str, Any]]:
        return [
            dict(claim)
            for claim in self.claims.values()
            if claim.get("status") == "active"
        ]

    def seed_claim(
        self,
        *,
        work_key: str,
        owner_id: str,
        lease_expires_at: str,
        mission_id: str = "mission-a",
        workspace_id: str = "workspace-a",
        task_id: str = "",
        status: str = "active",
    ) -> str:
        self._claim_counter += 1
        claim_id = f"seed-claim-{self._claim_counter}"
        self.claims[claim_id] = {
            "claim_id": claim_id,
            "mission_id": mission_id,
            "workspace_id": workspace_id,
            "task_id": task_id,
            "work_key": work_key,
            "owner_id": owner_id,
            "attempt_id": "seed",
            "lease_seconds": DEFAULT_LEASE_SECONDS,
            "status": status,
            "lease_expires_at": lease_expires_at,
            "created_at": self._stamp(),
        }
        return claim_id

    # --- worker wave receipt --------------------------------------------

    async def find_worker_wave_by_idempotency_key(
        self, *, workspace_id: str, mission_id: str, idempotency_key: str
    ) -> Mapping[str, Any] | None:
        wave_id = self.wave_by_key.get((workspace_id, mission_id, idempotency_key))
        if wave_id is None:
            return None
        wave = self.waves[wave_id]
        return {"wave_id": wave_id, "status": wave["status"]}

    async def get_worker_wave(
        self, *, workspace_id: str, mission_id: str, wave_id: str
    ) -> Mapping[str, Any] | None:
        wave = self.waves.get(wave_id)
        if (
            wave is None
            or wave["workspace_id"] != workspace_id
            or wave["mission_id"] != mission_id
        ):
            return None
        return {
            "wave_id": wave["wave_id"],
            "mission_id": wave["mission_id"],
            "workspace_id": wave["workspace_id"],
            "status": wave["status"],
            "selected_agent_ids": list(wave["selected_agent_ids"]),
            "agents": [self._agent_projection(row) for row in wave["agents"]],
            "result_summary": dict(wave["result_summary"]),
        }

    def _agent_projection(self, row: Mapping[str, Any]) -> dict[str, Any]:
        projected = {
            key: row.get(key)
            for key in (
                "wave_id",
                "mission_id",
                "agent_id",
                "task_id",
                "engine_id",
                "capability",
                "objective_sha256",
                "input_sha256",
                "estimated_tokens",
                "status",
                "result_summary",
                "stop_reason",
            )
        }
        return projected

    async def admit_worker_wave(self, **kwargs: Any) -> Mapping[str, Any]:
        self.admissions.append(dict(kwargs))
        key = (
            kwargs["workspace_id"],
            kwargs["mission_id"],
            kwargs["idempotency_key"],
        )
        if key in self.wave_by_key:
            return {
                "wave_id": self.wave_by_key[key],
                "status": "admitted",
                "replayed": True,
            }

        self._wave_counter += 1
        wave_id = f"wave-{self._wave_counter}"
        self.waves[wave_id] = {
            "wave_id": wave_id,
            "mission_id": kwargs["mission_id"],
            "workspace_id": kwargs["workspace_id"],
            "status": "admitted",
            "idempotency_key": kwargs["idempotency_key"],
            "request_fingerprint": kwargs["request_fingerprint"],
            "correlation_id": kwargs["correlation_id"],
            "selected_agent_ids": [row["agent_id"] for row in kwargs["agents"]],
            "agents": [
                {
                    "wave_id": wave_id,
                    "mission_id": kwargs["mission_id"],
                    "agent_id": row["agent_id"],
                    "task_id": row["task_id"],
                    "engine_id": row.get("engine_id", ""),
                    "capability": row.get("capability", ""),
                    "objective_sha256": row.get("objective_sha256", ""),
                    "input_sha256": row.get("input_sha256", ""),
                    "estimated_tokens": row.get("estimated_tokens", 0),
                    "status": "reserved",
                    "result_summary": {},
                    "stop_reason": None,
                }
                for row in kwargs["agents"]
            ],
            "result_summary": {},
            "created_at": self._stamp(),
            "updated_at": self._stamp(),
        }
        self.wave_by_key[key] = wave_id
        return {"wave_id": wave_id, "status": "admitted", "replayed": False}

    async def claim_worker_wave_agent(
        self, *, workspace_id: str, mission_id: str, wave_id: str, agent_id: str
    ) -> Mapping[str, Any]:
        wave = self.waves.get(wave_id)
        if (
            wave is None
            or wave["workspace_id"] != workspace_id
            or wave["mission_id"] != mission_id
            or agent_id not in {row["agent_id"] for row in wave["agents"]}
        ):
            return {"claimed": False}
        return {"claimed": True, "status": "dispatching"}

    async def finish_worker_wave_agent(
        self,
        *,
        workspace_id: str,
        mission_id: str,
        wave_id: str,
        agent_id: str,
        status: str,
        result_summary: Mapping[str, Any] | None = None,
        stop_reason: str | None = None,
    ) -> Mapping[str, Any]:
        wave = self.waves.get(wave_id)
        if wave is not None:
            for row in wave["agents"]:
                if row["agent_id"] == agent_id:
                    row["status"] = status
                    row["result_summary"] = dict(result_summary or {})
                    row["stop_reason"] = stop_reason
                    break
            wave["updated_at"] = self._stamp()
        return {"updated": True, "status": status}

    async def finalize_worker_wave(
        self,
        *,
        workspace_id: str,
        mission_id: str,
        wave_id: str,
        result_summary: Mapping[str, Any] | None = None,
        stop_reason: str | None = None,
    ) -> Mapping[str, Any]:
        wave = self.waves[wave_id]
        statuses = [row["status"] for row in wave["agents"]]
        status = (
            "completed"
            if statuses and all(item == "completed" for item in statuses)
            else "needs_reconciliation"
        )
        wave["status"] = status
        wave["result_summary"] = dict(result_summary or {})
        wave["updated_at"] = self._stamp()
        return {"status": status}


class DeterministicColonyRuntime:
    """Runtime double: real snapshot shape, deterministic adapter output."""

    def __init__(
        self,
        store: InMemoryDurableColonyStore,
        *,
        mission_id: str,
        workspace_id: str,
        agents: Mapping[str, Mapping[str, Any]],
        task_status: Mapping[str, str],
        task_ids: Sequence[str],
        version: int = 3,
        summaries: Mapping[str, str] | None = None,
        outcomes: Mapping[str, str] | None = None,
    ) -> None:
        self.store = store
        self.mission_id = mission_id
        self.workspace_id = workspace_id
        self.snapshot_agents = {key: dict(value) for key, value in agents.items()}
        self.task_status = dict(task_status)
        self.task_ids = list(task_ids)
        self.version = version
        self.summaries = dict(summaries or {})
        self.outcomes = dict(outcomes or {})
        self.calls: list[dict[str, Any]] = []
        self.adapters = None

    @staticmethod
    def _bounded_input_mapping(values: Mapping[str, Any] | None) -> dict[str, Any]:
        return dict(values or {})

    async def ensure_task_dependencies_ready(
        self, *, mission_id: str, workspace_id: str, task_id: str
    ) -> None:
        return None

    async def load_snapshot(self, *, mission_id: str, workspace_id: str) -> Any:
        return SimpleNamespace(
            state_snapshot={
                "agents": {key: dict(value) for key, value in self.snapshot_agents.items()},
                "task_status": dict(self.task_status),
            },
            task_ids=list(self.task_ids),
            version=self.version,
        )

    async def execute_agent(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        agent_id = str(kwargs["agent_id"])
        outcome = self.outcomes.get(agent_id, "completed")
        if outcome == "raise":
            raise RuntimeError("simulated_adapter_failure")
        return SimpleNamespace(
            status=outcome,
            summary=self.summaries.get(agent_id, f"result from {agent_id}"),
            confidence=0.8,
            evidence=[{"ref": "e1"}],
            limitations=[],
        )


class ColonyHarness:
    """Phase-5-style entry point that calls the real bounded colony wrapper."""

    def __init__(
        self,
        *,
        store: InMemoryDurableColonyStore | None = None,
        mission_id: str = "mission-a",
        workspace_id: str = "workspace-a",
        agents: Mapping[str, Mapping[str, Any]] | None = None,
        task_status: Mapping[str, str] | None = None,
        task_ids: Sequence[str] | None = None,
        version: int = 3,
        summaries: Mapping[str, str] | None = None,
        outcomes: Mapping[str, str] | None = None,
    ) -> None:
        self.store = store if store is not None else InMemoryDurableColonyStore()
        self.mission_id = mission_id
        self.workspace_id = workspace_id
        self.agents = {key: dict(value) for key, value in (agents or {}).items()}
        self.task_status = (
            dict(task_status)
            if task_status is not None
            else {row["task_id"]: "approved" for row in self.agents.values()}
        )
        self.task_ids = (
            list(task_ids) if task_ids is not None else list(self.task_status)
        )
        self.runtime = DeterministicColonyRuntime(
            self.store,
            mission_id=mission_id,
            workspace_id=workspace_id,
            agents=self.agents,
            task_status=self.task_status,
            task_ids=self.task_ids,
            version=version,
            summaries=summaries,
            outcomes=outcomes,
        )

    def default_inputs(self, agent_id: str) -> dict[str, Any]:
        row = self.agents.get(agent_id) or {}
        return {
            "task_id": row.get("task_id") or agent_id,
            "capability": row.get("capability") or "",
            "depends_on": [],
        }

    def coordinator(self) -> BlackboardCoordinator:
        return BlackboardCoordinator(
            self.store,
            mission_id=self.mission_id,
            workspace_id=self.workspace_id,
        )

    async def run_colony(
        self,
        *,
        agent_ids: Sequence[str],
        objectives: Mapping[str, str] | None = None,
        inputs_by_agent: Mapping[str, Mapping[str, Any]] | None = None,
        idempotency_prefix: str = "colony-proof-0001",
        correlation_id: str = "correlation-proof-0001",
        max_parallel_agents: int = MAX_PARALLEL_AGENTS,
        claim_lease_seconds: int = DEFAULT_LEASE_SECONDS,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        allocation_mode: str = "planned",
    ) -> dict[str, Any]:
        requested = list(agent_ids)
        return await run_coordinated_wave(
            self.runtime,
            mission_id=self.mission_id,
            workspace_id=self.workspace_id,
            agent_ids=requested,
            objectives=(
                dict(objectives)
                if objectives is not None
                else {agent_id: f"objective for {agent_id}" for agent_id in requested}
            ),
            inputs_by_agent=(
                dict(inputs_by_agent)
                if inputs_by_agent is not None
                else {agent_id: self.default_inputs(agent_id) for agent_id in requested}
            ),
            idempotency_prefix=idempotency_prefix,
            correlation_id=correlation_id,
            timeout_seconds=timeout_seconds,
            max_parallel_agents=max_parallel_agents,
            claim_lease_seconds=claim_lease_seconds,
            allocation_mode=allocation_mode,
        )


def make_colony_agent(
    task_id: str,
    capability: str,
    *,
    engine: str = "engine-a",
    status: str = "spawned",
    tokens: int = 500,
) -> dict[str, Any]:
    """Build a worker-wave agent row shared by colony harness tests."""
    return {
        "status": status,
        "task_id": task_id,
        "engine_id": engine,
        "capability": capability,
        "estimated_tokens": tokens,
    }


def make_colony_harness(
    agents: Mapping[str, Mapping[str, Any]],
    *,
    store: InMemoryDurableColonyStore | None = None,
    mission_id: str = "mission-a",
    workspace_id: str = "workspace-a",
    task_status: Mapping[str, str] | None = None,
    task_ids: Sequence[str] | None = None,
    summaries: Mapping[str, str] | None = None,
    outcomes: Mapping[str, str] | None = None,
) -> ColonyHarness:
    """Build a ``ColonyHarness`` with the shared test defaults."""
    return ColonyHarness(
        store=store,
        mission_id=mission_id,
        workspace_id=workspace_id,
        agents=agents,
        task_status=task_status,
        task_ids=task_ids,
        summaries=summaries,
        outcomes=outcomes,
    )


__all__ = [
    "ColonyHarness",
    "DeterministicColonyRuntime",
    "InMemoryDurableColonyStore",
    "make_colony_agent",
    "make_colony_harness",
]
