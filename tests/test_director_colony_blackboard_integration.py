"""Live colony path over the durable blackboard coordination contract.

These tests exercise ``colony.run_coordinated_wave`` itself, not a wrapper. The
port below implements the durable colony board rules (scope, idempotency,
version gap, supersede, single resolution) so the real dispatch path is driven
against the same contract the migration RPCs enforce.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from services.director.orchestration.blackboard_coordination import (
    BlackboardCoordinator,
)
from services.director.orchestration.colony import (
    ColonyArtifactView,
    ColonySignalView,
    build_colony_context,
    run_coordinated_wave,
)
from services.director.orchestration.state_machine import MissionTransitionRejected


class DurableColonyPort:
    """Faithful in-process implementation of the durable colony board contract."""

    def __init__(self, *, mission_id: str = "mission-a", workspace_id: str = "workspace-a"):
        self.mission_id = mission_id
        self.workspace_id = workspace_id
        self.artifacts: dict[str, dict] = {}
        self.signals: dict[str, dict] = {}
        self.claims: dict[str, dict] = {}
        self.claim_attempts: list[dict] = []
        self.releases: list[dict] = []
        self.artifact_calls: list[dict] = []
        self.signal_calls: list[dict] = []
        self.admissions: list[dict] = []
        self.waves: dict[str, dict] = {}
        self.wave_by_key: dict[str, str] = {}
        self.agent_results: dict[str, str] = {}
        self.fail_artifact_writes = 0
        self.fail_signal_writes = 0
        self.race_next_artifact = False

    # --- board reads -----------------------------------------------------

    async def read_colony_board(self, *, workspace_id, mission_id, limit=50):
        def scoped(rows):
            return [
                dict(row)
                for row in rows.values()
                if row["workspace_id"] == workspace_id and row["mission_id"] == mission_id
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

    async def read_colony_artifact_stream(
        self, *, workspace_id, mission_id, kind, author_role, task_id
    ):
        versions = [
            row["version"]
            for row in self.artifacts.values()
            if row["workspace_id"] == workspace_id
            and row["mission_id"] == mission_id
            and row["kind"] == kind
            and row["author_role"] == author_role
            and row["task_id"] == task_id
        ]
        return {"max_version": max(versions) if versions else 0}

    async def read_colony_artifact(self, *, workspace_id, mission_id, entry_id):
        row = self.artifacts.get(entry_id)
        if row is None:
            return None
        if row["workspace_id"] != workspace_id or row["mission_id"] != mission_id:
            return None
        return dict(row)

    # --- artifact / signal writes ---------------------------------------

    async def publish_colony_artifact(self, **kwargs):
        self.artifact_calls.append(dict(kwargs))
        if self.fail_artifact_writes:
            self.fail_artifact_writes -= 1
            raise RuntimeError("simulated_durable_write_failure")
        if kwargs["workspace_id"] != self.workspace_id or kwargs["mission_id"] != self.mission_id:
            raise ValueError("colony_scope_violation")
        existing = self.artifacts.get(kwargs["entry_id"])
        if existing is not None:
            if any(
                existing[key] != kwargs[key]
                for key in ("kind", "author_role", "task_id", "version", "content_digest")
            ):
                raise ValueError("colony_artifact_id_conflict")
            return {
                "entry_id": existing["entry_id"],
                "version": existing["version"],
                "replayed": True,
            }
        same_stream = [
            row
            for row in self.artifacts.values()
            if row["kind"] == kwargs["kind"]
            and row["author_role"] == kwargs["author_role"]
            and row["task_id"] == kwargs["task_id"]
        ]
        # The migration's unique index is (mission, kind, author_role, task,
        # version); enforce it so concurrency tests cannot pass vacuously.
        if any(row["version"] == kwargs["version"] for row in same_stream):
            raise ValueError("colony_artifact_version_conflict")
        if kwargs["version"] > 1 and not any(
            row["version"] == kwargs["version"] - 1 for row in same_stream
        ):
            raise ValueError("colony_artifact_version_gap")
        if kwargs["supersedes"] and kwargs["supersedes"] not in self.artifacts:
            raise ValueError("colony_artifact_supersedes_unknown")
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
            "created_at": f"2026-12-20T00:00:{len(self.artifacts):02d}+00:00",
        }
        if self.race_next_artifact:
            # A concurrent writer wins the version first, then this call fails.
            self.race_next_artifact = False
            raise RuntimeError("simulated_concurrent_publish")
        return {
            "entry_id": kwargs["entry_id"],
            "version": kwargs["version"],
            "replayed": False,
        }

    async def publish_colony_signal(self, **kwargs):
        self.signal_calls.append(dict(kwargs))
        if self.fail_signal_writes:
            self.fail_signal_writes -= 1
            raise RuntimeError("simulated_durable_write_failure")
        if kwargs["workspace_id"] != self.workspace_id or kwargs["mission_id"] != self.mission_id:
            raise ValueError("colony_scope_violation")
        existing = self.signals.get(kwargs["signal_id"])
        if existing is not None:
            if any(
                existing[key] != kwargs[key]
                for key in ("kind", "task_id", "summary", "resolves_signal_id")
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
            "created_at": f"2026-12-20T01:00:{len(self.signals):02d}+00:00",
        }
        return {"signal_id": kwargs["signal_id"], "replayed": False}

    # --- claims ----------------------------------------------------------

    async def claim_colony_work(self, **kwargs):
        self.claim_attempts.append(dict(kwargs))
        claim_id = f"claim-{len(self.claims) + 1}"
        self.claims[claim_id] = {
            "claim_id": claim_id,
            "mission_id": kwargs["mission_id"],
            "workspace_id": kwargs["workspace_id"],
            "work_key": kwargs["work_key"],
            "owner_id": kwargs["owner_id"],
            "status": "active",
            "lease_expires_at": "2026-12-20T12:05:00+00:00",
            "created_at": f"2026-12-20T02:00:{len(self.claims):02d}+00:00",
        }
        return {
            "claimed": True,
            "claim_id": claim_id,
            "owner_id": kwargs["owner_id"],
            "lease_expires_at": "2026-12-20T12:05:00+00:00",
        }

    async def release_colony_work(self, *, claim_id, owner_id):
        self.releases.append({"claim_id": claim_id, "owner_id": owner_id})
        self.claims.pop(claim_id, None)
        return {"released": True}

    # --- worker wave receipt --------------------------------------------

    async def find_worker_wave_by_idempotency_key(self, *, workspace_id, mission_id, idempotency_key):
        wave_id = self.wave_by_key.get(idempotency_key)
        if wave_id is None:
            return None
        wave = self.waves[wave_id]
        return {"wave_id": wave_id, "status": wave["status"]}

    async def get_worker_wave(self, *, workspace_id, mission_id, wave_id):
        return self.waves.get(wave_id)

    async def admit_worker_wave(self, **kwargs):
        self.admissions.append(dict(kwargs))
        key = kwargs["idempotency_key"]
        if key in self.wave_by_key:
            return {"wave_id": self.wave_by_key[key], "status": "admitted", "replayed": True}
        wave_id = f"wave-{len(self.waves) + 1}"
        self.agent_results = {}
        self.waves[wave_id] = {
            "wave_id": wave_id,
            "mission_id": kwargs["mission_id"],
            "workspace_id": kwargs["workspace_id"],
            "status": "admitted",
            "selected_agent_ids": [row["agent_id"] for row in kwargs["agents"]],
            # Match the real store's agent projection: it never returns the
            # request-side objective hash, only the persisted assignment.
            "agents": [
                {
                    "wave_id": wave_id,
                    "mission_id": kwargs["mission_id"],
                    "agent_id": row["agent_id"],
                    "task_id": row["task_id"],
                    "engine_id": row.get("engine_id", ""),
                    "capability": row.get("capability", ""),
                    "estimated_tokens": row.get("estimated_tokens", 0),
                    "status": "reserved",
                }
                for row in kwargs["agents"]
            ],
            "result_summary": {},
        }
        self.wave_by_key[key] = wave_id
        return {"wave_id": wave_id, "status": "admitted", "replayed": False}

    async def claim_worker_wave_agent(self, **kwargs):
        return {"claimed": True, "status": "dispatching"}

    async def finish_worker_wave_agent(self, *, agent_id, status, **kwargs):
        self.agent_results[agent_id] = status
        return {"updated": True, "status": status}

    async def finalize_worker_wave(self, *, wave_id, result_summary, **kwargs):
        statuses = list(self.agent_results.values())
        status = (
            "completed"
            if statuses and all(item == "completed" for item in statuses)
            else "needs_reconciliation"
        )
        self.waves[wave_id]["status"] = status
        self.waves[wave_id]["result_summary"] = dict(result_summary)
        return {"status": status}


class DurableColonyRuntime:
    def __init__(
        self,
        store: DurableColonyPort,
        *,
        status: str = "completed",
        summary: str = "agent evidence",
    ):
        self.store = store
        self.status = status
        self.summary = summary
        self.calls: list[dict] = []
        self.version = 3
        self.adapters = None
        self.snapshot_agents = {
            "agent-a": {
                "status": "spawned",
                "task_id": "task-1",
                "engine_id": "engine-a",
                "capability": "research",
                "estimated_tokens": 1200,
            },
            "agent-b": {
                "status": "spawned",
                "task_id": "task-2",
                "engine_id": "engine-b",
                "capability": "writing",
                "estimated_tokens": 1200,
            },
        }
        self.task_status = {"task-1": "approved", "task-2": "approved"}

    @staticmethod
    def _bounded_input_mapping(values):
        return dict(values or {})

    async def ensure_task_dependencies_ready(self, *, mission_id, workspace_id, task_id):
        return None

    async def load_snapshot(self, *, mission_id, workspace_id):
        return SimpleNamespace(
            state_snapshot={
                "agents": dict(self.snapshot_agents),
                "task_status": dict(self.task_status),
            },
            task_ids=["task-1", "task-2"],
            version=self.version,
        )

    async def execute_agent(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(
            status=self.status,
            summary=self.summary,
            confidence=0.7,
            evidence=[{"ref": "e"}],
            limitations=[],
        )


def _inputs():
    return {
        "agent-a": {"task_id": "task-1", "capability": "research", "depends_on": []},
        "agent-b": {"task_id": "task-2", "capability": "writing", "depends_on": []},
    }


async def _seed(port: DurableColonyPort):
    coordinator = BlackboardCoordinator(
        port, mission_id=port.mission_id, workspace_id=port.workspace_id
    )
    await coordinator.rehydrate()
    return coordinator


async def _run(runtime, *, agent_ids=("agent-a",), prefix="colony-blackboard-0001"):
    return await run_coordinated_wave(
        runtime,
        mission_id="mission-a",
        workspace_id="workspace-a",
        agent_ids=list(agent_ids),
        objectives={agent_id: f"do {agent_id}" for agent_id in agent_ids},
        inputs_by_agent=_inputs(),
        idempotency_prefix=prefix,
        correlation_id="correlation-blackboard-0001",
    )


# --- peer context consumption ----------------------------------------------


def test_build_colony_context_consumes_discoveries_and_all_shared_kinds():
    signals = [
        ColonySignalView(signal_id="1" * 64, kind="discovery", task_id="t2", summary="UTC timestamps"),
        ColonySignalView(signal_id="2" * 64, kind="blocker", task_id="t3", summary="open blocker"),
        ColonySignalView(signal_id="3" * 64, kind="blocker", task_id="t4", summary="resolved blocker"),
        ColonySignalView(
            signal_id="4" * 64, kind="resolution", task_id="t4", resolves_signal_id="3" * 64
        ),
    ]
    artifacts = [
        ColonyArtifactView("a" * 64, "finding", "t2", "research", 1, "peer finding"),
        ColonyArtifactView("b" * 64, "critique", "t2", "review", 1, "needs a source"),
        ColonyArtifactView("c" * 64, "verdict", "t2", "review", 1, "revise"),
        ColonyArtifactView("d" * 64, "revision", "t2", "research", 2, "added source"),
        ColonyArtifactView("e" * 64, "source", "t2", "research", 1, "canonical reference"),
        ColonyArtifactView("f" * 64, "critique", "t1", "review", 1, "own task critique"),
        ColonyArtifactView("9" * 64, "draft", "t2", "research", 1, "unrevised private draft"),
    ]

    block = build_colony_context(mission_id="mission-a", workspace_id="workspace-a", signals=signals, artifacts=artifacts, current_task_id="t1")

    for expected in ("DISCOVERY", "CRITIQUE", "VERDICT", "REVISION", "SOURCE", "FINDING"):
        assert expected in block
    # A draft is private working state and must never leak into peer context.
    assert "DRAFT" not in block
    assert "unrevised private draft" not in block
    assert "UTC timestamps" in block
    assert "open blocker" in block
    assert "resolved blocker" not in block
    assert "own task critique" not in block
    assert "not authorization" in block


@pytest.mark.asyncio
async def test_live_wave_reads_discoveries_and_all_shared_kinds_before_dispatch():
    port = DurableColonyPort()
    coordinator = await _seed(port)
    await coordinator.publish_signal(
        kind="discovery", task_id="task-2", author_role="research", summary="UTC timestamps"
    )
    await coordinator.publish_artifact(
        kind="finding", author_role="research", task_id="task-2", content_summary="peer finding"
    )
    await coordinator.publish_artifact(
        kind="critique", author_role="review", task_id="task-2", content_summary="needs a source"
    )
    await coordinator.publish_artifact(
        kind="verdict", author_role="review", task_id="task-2", content_summary="revise"
    )
    await coordinator.publish_artifact(
        kind="revision", author_role="research", task_id="task-2", content_summary="added source"
    )
    await coordinator.publish_artifact(
        kind="source", author_role="research", task_id="task-2", content_summary="canonical reference"
    )
    await coordinator.publish_signal(
        kind="blocker", task_id="task-3", author_role="research", summary="open blocker"
    )
    resolved = await coordinator.publish_signal(
        kind="blocker", task_id="task-4", author_role="research", summary="resolved blocker"
    )
    await coordinator.publish_signal(
        kind="resolution",
        task_id="task-4",
        author_role="research",
        summary="resolved",
        resolves_signal_id=resolved["signal_id"],
    )
    await coordinator.publish_artifact(
        kind="critique", author_role="review", task_id="task-1", content_summary="own task critique"
    )

    runtime = DurableColonyRuntime(port)
    result = await _run(runtime)

    assert result["status"] == "completed"
    assert len(runtime.calls) == 1
    dispatched = runtime.calls[0]["inputs"]
    source = dispatched["source_material"]
    for expected in ("DISCOVERY", "CRITIQUE", "VERDICT", "REVISION", "SOURCE", "FINDING"):
        assert expected in source
    assert "UTC timestamps" in source
    assert "open blocker" in source
    assert "resolved blocker" not in source
    assert "own task critique" not in source
    assert dispatched["colony_work_key"] == "task-1:research"
    assert "not authorization" in source


# --- fingerprint / peer-context stability ----------------------------------


@pytest.mark.asyncio
async def test_peer_context_is_delivered_but_excluded_from_the_durable_fingerprint():
    async def fingerprint(discovery: str):
        port = DurableColonyPort()
        coordinator = await _seed(port)
        await coordinator.publish_signal(
            kind="discovery", task_id="task-2", author_role="research", summary=discovery
        )
        runtime = DurableColonyRuntime(port)
        await _run(runtime)
        assert runtime.calls[0]["inputs"]["source_material"].count(discovery) == 1
        return (
            port.admissions[0]["request_fingerprint"],
            port.admissions[0]["agents"][0]["input_sha256"],
        )

    first = await fingerprint("stable discovery")
    second = await fingerprint("stable discovery")
    different = await fingerprint("different discovery")

    assert first == second
    # Derived peer context must reach the adapter but must not change the
    # durable request identity, or a replay after the board changes is rejected.
    assert first[0] == different[0]
    assert first[1] == different[1]


# --- crash / replay repair --------------------------------------------------


@pytest.mark.asyncio
async def test_replay_repairs_lost_publication_without_adapter_or_claim():
    port = DurableColonyPort()
    runtime = DurableColonyRuntime(port, summary="the durable finding")
    first = await _run(runtime, prefix="colony-replay-0001")
    assert first["replayed"] is False
    assert len(runtime.calls) == 1
    assert port.claim_attempts and len(port.claim_attempts) == 1

    # Simulate a crash after the durable wave receipt but before coordination writes.
    port.artifacts.clear()
    port.signals.clear()
    claim_count = len(port.claim_attempts)

    replay = await _run(runtime, prefix="colony-replay-0001")

    assert replay["replayed"] is True
    assert len(runtime.calls) == 1, "replay must never re-invoke an adapter"
    assert len(port.claim_attempts) == claim_count, "replay must never reacquire a claim"
    assert replay["results"][0]["summary"] == "the durable finding"
    repaired = [
        row for row in port.artifacts.values()
        if row["task_id"] == "task-1" and row["kind"] == "finding"
    ]
    assert len(repaired) == 1
    assert repaired[0]["content_summary"] == "the durable finding"
    assert any(row["kind"] == "discovery" for row in port.signals.values())
    assert replay["colony"]["persistence_degraded"] is False


@pytest.mark.asyncio
async def test_replay_repair_is_idempotent():
    port = DurableColonyPort()
    runtime = DurableColonyRuntime(port)
    await _run(runtime, prefix="colony-replay-0002")
    port.artifacts.clear()
    port.signals.clear()

    await _run(runtime, prefix="colony-replay-0002")
    artifact_count = len(port.artifacts)
    signal_count = len(port.signals)

    await _run(runtime, prefix="colony-replay-0002")

    assert len(port.artifacts) == artifact_count
    assert len(port.signals) == signal_count
    assert len(runtime.calls) == 1


@pytest.mark.asyncio
async def test_replay_repairs_from_receipt_even_if_snapshot_lost_the_agent():
    port = DurableColonyPort()
    runtime = DurableColonyRuntime(port, summary="receipt-backed finding")
    await _run(runtime, prefix="colony-replay-0003")
    port.artifacts.clear()
    port.signals.clear()

    # The live mission snapshot no longer carries the agent; the durable receipt does.
    runtime.snapshot_agents = {}

    replay = await _run(runtime, prefix="colony-replay-0003")

    assert replay["replayed"] is True
    assert len(runtime.calls) == 1
    repaired = [
        row for row in port.artifacts.values()
        if row["task_id"] == "task-1" and row["kind"] == "finding"
    ]
    assert len(repaired) == 1
    assert repaired[0]["content_summary"] == "receipt-backed finding"
    assert replay["colony"]["persistence_degraded"] is False


# --- publication failure evidence ------------------------------------------


@pytest.mark.asyncio
async def test_partial_write_failure_is_degraded_and_never_claimed_as_success():
    port = DurableColonyPort()
    port.fail_signal_writes = 99
    runtime = DurableColonyRuntime(port)

    result = await _run(runtime, prefix="colony-partial-0001")

    assert result["status"] == "completed"
    assert len(runtime.calls) == 1
    assert result["colony"]["persistence_degraded"] is True
    assert result["colony"]["published_signals"] == []
    assert any(
        "discovery_publish_failed" in error
        for error in result["colony"]["publication_errors"]
    )
    assert result["colony"]["blackboard"]["publish_permitted"] is False


@pytest.mark.asyncio
async def test_total_publication_failure_is_reported_as_degraded_not_success():
    port = DurableColonyPort()
    port.fail_artifact_writes = 99
    port.fail_signal_writes = 99
    runtime = DurableColonyRuntime(port)

    result = await _run(runtime, prefix="colony-total-failure-0001")

    assert result["status"] == "completed"
    assert result["colony"]["persistence_degraded"] is True
    assert result["colony"]["published_artifacts"] == []
    assert result["colony"]["publication_errors"]


# --- blockers ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_failed_agent_publishes_blocker_consumed_by_next_wave():
    port = DurableColonyPort()
    failing = DurableColonyRuntime(port, status="failed", summary="adapter exploded")
    first = await _run(failing, agent_ids=("agent-a",), prefix="colony-blocker-0001")
    assert first["replayed"] is False
    blockers = [row for row in port.signals.values() if row["kind"] == "blocker"]
    assert len(blockers) == 1
    assert blockers[0]["task_id"] == "task-1"

    peer = DurableColonyRuntime(port, status="completed", summary="second wave")
    second = await _run(peer, agent_ids=("agent-b",), prefix="colony-blocker-0002")
    assert second["status"] == "completed"
    source = peer.calls[0]["inputs"]["source_material"]
    assert "BLOCKER on task task-1" in source


# --- scope ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cross_mission_rows_fail_closed_and_release_claims():
    class LeakyPort(DurableColonyPort):
        async def read_colony_board(self, *, workspace_id, mission_id, limit=50):
            board = await super().read_colony_board(
                workspace_id=workspace_id, mission_id=mission_id, limit=limit
            )
            board["artifacts"].append(
                {
                    "entry_id": "z" * 64,
                    "mission_id": "other-mission",
                    "workspace_id": workspace_id,
                    "kind": "finding",
                    "author_role": "research",
                    "task_id": "task-2",
                    "version": 1,
                    "content_summary": "leaked across missions",
                    "created_at": "2026-12-20T00:00:00+00:00",
                }
            )
            return board

    port = LeakyPort()
    runtime = DurableColonyRuntime(port)

    with pytest.raises(Exception) as excinfo:
        await _run(runtime, prefix="colony-scope-0001")

    assert "blackboard_scope_violation" in str(excinfo.value)
    assert runtime.calls == []
    assert port.claims == {}
    assert port.releases, "claims acquired before the failed read must be released"


# --- concurrent version conflict -------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_version_conflict_is_recovered_without_duplicate():
    port = DurableColonyPort()
    port.race_next_artifact = True
    runtime = DurableColonyRuntime(port, summary="raced finding")

    result = await _run(runtime, prefix="colony-race-0001")

    findings = [
        row for row in port.artifacts.values()
        if row["task_id"] == "task-1" and row["kind"] == "finding"
    ]
    assert len(findings) == 1
    assert findings[0]["content_summary"] == "raced finding"
    assert result["colony"]["persistence_degraded"] is False


# --- fail closed / authority ------------------------------------------------


@pytest.mark.asyncio
async def test_missing_durable_port_fails_closed_without_dispatch():
    class NoBoardPort:
        async def find_worker_wave_by_idempotency_key(self, **kwargs):
            return None

        async def get_worker_wave(self, **kwargs):
            return None

    runtime = DurableColonyRuntime(NoBoardPort())

    with pytest.raises(MissionTransitionRejected) as excinfo:
        await _run(runtime, prefix="colony-no-port-0001")

    assert excinfo.value.args[0] == "colony_store_contract_unavailable"
    assert runtime.calls == []


@pytest.mark.asyncio
async def test_live_wave_never_escalates_authority():
    port = DurableColonyPort()
    runtime = DurableColonyRuntime(port)

    result = await _run(runtime, prefix="colony-authority-0001")

    assert result["authority"] == "advisory_only"
    assert result["external_actions_permitted"] is False
    assert result["task_approval_or_verification_performed"] is False
    assert result["colony"]["authority"] == "advisory_only"
    assert result["colony"]["external_actions_permitted"] is False
    assert result["colony"]["automatic_retry_permitted"] is False
    assert result["colony"]["blackboard"]["publish_permitted"] is False
    assert result["colony"]["blackboard"]["authority"] == "advisory_only"
