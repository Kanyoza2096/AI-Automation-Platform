import asyncio
import copy
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
import pytest

from services.director.evidence_verification import (
    build_verification_record,
    evidence_hashes_for_refs,
)
from services.director.orchestration.state_machine import MissionTransitionRejected
from services.director.orchestration.swarm_planning import SwarmCandidate, SwarmLimits

from services.director.orchestration import (
    AdapterRegistry,
    EngineContribution,
    MissionOrchestrationRuntime,
    MissionRuntimeConflict,
    MissionRuntimeStore,
    MissionRuntimeStoreError,
    MissionRuntimeNotFound,
    MissionStateMachine,
    MissionTaskContext,
    MissionTaskNotReady,
    build_default_adapter_registry,
    ConditionEngineMissionAdapter,
    MetaEngineMissionAdapter,
    assess_execution_recovery,
)
from tests.verification_support import (
    attach_trusted_verification,
    issue_with_authority_key,
)


def independent_verification(
    store, *, verification_id, verifier_id="independent-reviewer", authority=None
):
    task_result = store.row["state_snapshot"]["task_results"][store.task_id]
    evidence_refs = tuple(task_result.get("evidence_refs") or ())
    record = build_verification_record(
        verification_id=verification_id,
        workspace_id=store.workspace_id,
        mission_id=store.mission_id,
        task_id=store.task_id,
        verifier_id=verifier_id,
        producer_id=str(task_result.get("engine_id") or ""),
        method="independent_review",
        independent=True,
        evidence_refs=evidence_refs,
        checked_evidence_hashes=evidence_hashes_for_refs(evidence_refs),
        result="PASS",
        reason="independent review of task evidence",
    )
    if authority is not None:
        record = issue_with_authority_key(authority, record)
    return record


def attach_verification_source(runtime, store):
    refs = tuple(
        (store.row["state_snapshot"]["task_results"][store.task_id] or {}).get(
            "evidence_refs"
        )
        or ()
    )
    authority, _, registry = attach_trusted_verification(
        runtime,
        refs,
        workspace_id=store.workspace_id,
        mission_id=store.mission_id,
        task_id=store.task_id,
    )
    return authority, registry


class MemoryMissionStore:
    MAX_EVENT_READ_LIMIT = 500
    MAX_EVENT_SCAN_LIMIT = 5000

    def __init__(self):
        self.workspace_id = "workspace-runtime-test"
        self.mission_id = "mission-runtime-test"
        self.task_id = "task-runtime-test"
        self.row = {
            "mission_id": self.mission_id,
            "scope_type": "workspace",
            "workspace_id": self.workspace_id,
            "version": 0,
            "status": "admitted",
            "phase": "admission",
            "task_ids": [self.task_id],
            "state_snapshot": MissionStateMachine.initial_state([self.task_id]),
        }
        self.task = {
            "id": self.task_id,
            "scope_type": "workspace",
            "workspace_id": self.workspace_id,
            "status": "approval_required",
            "payload": {
                "id": self.task_id,
                "scope_type": "workspace",
                "workspace_id": self.workspace_id,
                "mission_id": self.mission_id,
                "status": "approval_required",
            },
        }
        self.events = []
        self.idempotency = {}
        self.extra_tasks: dict[str, dict] = {}
        self.fail_atomic_approval = False
        self.worker_waves: dict[str, dict] = {}
        self.worker_wave_agents: dict[str, dict[str, dict]] = {}
        self.workspace_admission_policy = {
            "schema_version": "kdo.director.mission-admission-policy.v1",
            "enabled": True,
            "auto_admit_actions": [],
            "approval_modes": {},
            "max_estimated_tokens": 12000,
            "max_tasks": 6,
            "allowed_specialists": [
                {"engine_id": "content_intelligence", "capability": "research.analyze"},
                {"engine_id": "meta_engine", "capability": "research.analyze"},
                {"engine_id": "meta_engine", "capability": "review.analyze"},
                {"engine_id": "independent_reviewer", "capability": "review.evaluate"},
                {"engine_id": "condition_engine", "capability": "research.analyze"},
                {"engine_id": "condition_engine", "capability": "calculate_brand_health"},
                {"engine_id": "content_drafting", "capability": "content.draft_text"},
            ],
        }
        # Model the database row-lock boundary for concurrent approval tests.
        self._approval_lock = asyncio.Lock()

    async def get_workspace_admission_policy_record(self, workspace_id):
        if workspace_id != self.workspace_id:
            return None
        return {
            "workspace_id": workspace_id,
            "policy": copy.deepcopy(self.workspace_admission_policy),
            "revision": 1,
            "updated_at": "2026-01-01T00:00:00+00:00",
        }

    async def get_mission(self, *, mission_id, scope_type, workspace_id=None):
        if (
            mission_id != self.mission_id
            or scope_type != "workspace"
            or workspace_id != self.workspace_id
        ):
            return None
        return copy.deepcopy(self.row)

    async def get_workspace_task(self, *, task_id, workspace_id, mission_id):
        if workspace_id != self.workspace_id or mission_id != self.mission_id:
            return None
        if task_id == self.task_id:
            return copy.deepcopy(self.task)
        extra = self.extra_tasks.get(task_id)
        return copy.deepcopy(extra) if extra else None

    async def find_event(self, *, mission_id, scope_type, workspace_id, idempotency_key, event_type, task_id):
        if mission_id != self.mission_id or scope_type != "workspace" or workspace_id != self.workspace_id:
            return None
        return next((
            copy.deepcopy(event) for event in self.events
            if event.get("idempotency_key") == idempotency_key
            and event.get("event_type") == event_type
            and event.get("task_id") == task_id
        ), None)

    async def sync_workspace_task_status(
        self, *, task_id, workspace_id, mission_id, target_status,
        expected_statuses, result=None, error=None
    ):
        row = await self.get_workspace_task(
            task_id=task_id, workspace_id=workspace_id, mission_id=mission_id
        )
        if row is None:
            raise RuntimeError("task_scope_not_found")
        if row["status"] == target_status:
            return row
        if row["status"] not in set(expected_statuses):
            raise RuntimeError("task_status_conflict")
        self.task["status"] = target_status
        self.task["payload"]["status"] = target_status
        if result is not None:
            self.task["payload"]["result"] = copy.deepcopy(dict(result))
        if error is not None:
            self.task["payload"]["error"] = error
        elif target_status in {"approved", "executing", "completed", "verified", "approval_required"}:
            self.task["payload"]["error"] = None
        return copy.deepcopy(self.task)

    async def approve_workspace_task_atomic(
        self, *, event, task_id, approved_by, approved_at
    ):
        # The production RPC serializes contenders by locking mission then task.
        # Yield while holding this lock so the test exercises a real async race.
        async with self._approval_lock:
            await asyncio.sleep(0)
            return await self._approve_workspace_task_atomic_unlocked(
                event=event, task_id=task_id,
                approved_by=approved_by, approved_at=approved_at,
            )

    async def _approve_workspace_task_atomic_unlocked(
        self, *, event, task_id, approved_by, approved_at
    ):
        if self.fail_atomic_approval:
            raise RuntimeError("simulated_atomic_approval_rpc_failure")
        existing = self.idempotency.get(event.idempotency_key)
        if existing:
            durable = next(
                (item for item in self.events if item["idempotency_key"] == event.idempotency_key),
                None,
            )
            if (
                existing["fingerprint"] != event.request_fingerprint
                or not durable
                or durable["actor_type"] != "operator"
                or durable["actor_id"] != approved_by
                or durable["payload"].get("approved_at") != approved_at
                or self.task["status"] != "approved"
                or self.task["payload"].get("approved_by") != approved_by
                or self.task["payload"].get("approved_at") != approved_at
            ):
                return {"error": "director_atomic_task_approval_replay_conflict"}
            return {"replayed": True, "version": self.row["version"]}
        if self.task["status"] != "approval_required":
            return {"error": "director_atomic_task_approval_state_conflict"}
        if (self.row["state_snapshot"].get("task_status") or {}).get(task_id) != "approval_required":
            return {"error": "director_atomic_task_approval_state_conflict"}

        # Simulate a single transaction: restore all durable structures if
        # event append fails, and publish task provenance only on success.
        previous_row = copy.deepcopy(self.row)
        previous_task = copy.deepcopy(self.task)
        previous_events = copy.deepcopy(self.events)
        previous_idempotency = copy.deepcopy(self.idempotency)
        result = await self.append_event(event)
        if result.get("error"):
            self.row = previous_row
            self.task = previous_task
            self.events = previous_events
            self.idempotency = previous_idempotency
            return result
        self.task["status"] = "approved"
        self.task["payload"].update({
            "status": "approved",
            "approved_by": approved_by,
            "approved_at": approved_at,
        })
        return result | {
            "task_id": task_id,
            "task_status": "approved",
            "approved_by": approved_by,
            "approved_at": approved_at,
        }

    async def append_event(self, event):
        existing = self.idempotency.get(event.idempotency_key)
        if existing:
            if existing["fingerprint"] != event.request_fingerprint:
                return {"error": "director_mission_event_idempotency_conflict"}
            return {"replayed": True, "version": self.row["version"]}
        if event.message_id and any(
            item.get("message_id") == event.message_id for item in self.events
        ):
            return {"error": "director_mission_event_message_id_conflict"}
        if event.expected_version != self.row["version"]:
            return {"error": "director_mission_version_conflict"}
        # Mirror the production RPC transaction: validate and update the
        # canonical task before committing the mission snapshot/event.
        if event.task_sync:
            sync = dict(event.task_sync)
            target = sync["target_status"]
            current = self.task["status"]
            if current != target and current not in set(sync["expected_statuses"]):
                return {"error": "atomic_task_sync_status_conflict"}
            if current != target:
                next_payload = copy.deepcopy(self.task["payload"])
                next_payload["status"] = target
                if sync.get("result") is not None:
                    next_payload["result"] = copy.deepcopy(sync["result"])
                if sync.get("error") is not None:
                    next_payload["error"] = sync["error"]
                elif target in {"approved", "executing", "completed", "verified", "approval_required"}:
                    next_payload["error"] = None
                self.task["status"] = target
                self.task["payload"] = next_payload
        version = self.row["version"] + 1
        self.row.update({
            "version": version,
            "status": event.status,
            "phase": event.phase,
            "state_snapshot": copy.deepcopy(dict(event.state_snapshot)),
        })
        self.events.append({
            "event_id": f"event-{version}",
            "mission_id": self.mission_id,
            "scope_type": "workspace",
            "workspace_id": self.workspace_id,
            "sequence_number": version,
            "event_type": event.event_type,
            "idempotency_key": event.idempotency_key,
            "actor_type": event.actor_type,
            "actor_id": event.actor_id,
            "recipient_type": event.recipient_type,
            "recipient_id": event.recipient_id,
            "request_fingerprint": event.request_fingerprint,
            "task_id": event.task_id,
            "message_id": event.message_id,
            "thread_id": event.thread_id,
            "round_number": event.round_number,
            "correlation_id": event.correlation_id,
            "evidence_refs": copy.deepcopy(list(event.evidence_refs)),
            "payload": copy.deepcopy(dict(event.payload)),
            "evidence_refs": copy.deepcopy(list(event.evidence_refs)),
            "status": event.status,
            "phase": event.phase,
        })
        self.idempotency[event.idempotency_key] = {
            "fingerprint": event.request_fingerprint,
            "version": version,
        }
        return {"replayed": False, "version": version}

    async def find_event(
        self, *, mission_id, scope_type, workspace_id, idempotency_key, event_type, task_id
    ):
        if mission_id != self.mission_id or workspace_id != self.workspace_id:
            return None
        for event in self.events:
            if (
                event.get("idempotency_key") == idempotency_key
                and event.get("event_type") == event_type
                and event.get("task_id") == task_id
            ):
                return copy.deepcopy(event)
        return None

    async def find_event_by_message_id(
        self, *, mission_id, scope_type, workspace_id, event_type, message_id
    ):
        if mission_id != self.mission_id or workspace_id != self.workspace_id:
            return None
        for event in reversed(self.events):
            if (
                event.get("event_type") == event_type
                and event.get("message_id") == message_id
            ):
                return copy.deepcopy(event)
        return None

    async def list_events(self, *, mission_id, scope_type, workspace_id=None, limit=100):
        if mission_id != self.mission_id or workspace_id != self.workspace_id:
            return []
        return copy.deepcopy(self.events[:limit])


    async def list_events_page(
        self, *, mission_id, scope_type, workspace_id=None, after_sequence=None, limit=500
    ):
        if mission_id != self.mission_id or workspace_id != self.workspace_id:
            return []
        rows = [
            copy.deepcopy(event) for event in self.events
            if after_sequence is None
            or int(event.get("sequence_number", 0)) > int(after_sequence)
        ]
        rows.sort(key=lambda event: int(event.get("sequence_number", 0)))
        return rows[:limit]

    async def find_worker_wave_by_idempotency_key(
        self, *, workspace_id, mission_id, idempotency_key
    ):
        if workspace_id != self.workspace_id or mission_id != self.mission_id:
            return None
        for wave in self.worker_waves.values():
            if wave.get("idempotency_key") == idempotency_key:
                return copy.deepcopy({
                    "wave_id": wave["wave_id"],
                    "mission_id": wave["mission_id"],
                    "workspace_id": wave["workspace_id"],
                    "status": wave["status"],
                    "request_fingerprint": wave["request_fingerprint"],
                })
        return None

    async def admit_worker_wave(
        self, *, workspace_id, mission_id, idempotency_key, request_fingerprint,
        correlation_id, agents,
    ):
        if workspace_id != self.workspace_id or mission_id != self.mission_id:
            raise ValueError("worker_wave_scope_mismatch")
        existing = await self.find_worker_wave_by_idempotency_key(
            workspace_id=workspace_id, mission_id=mission_id,
            idempotency_key=idempotency_key,
        )
        if existing:
            if existing["request_fingerprint"] != request_fingerprint:
                raise ValueError("director_worker_wave_idempotency_conflict")
            return {**existing, "replayed": True}
        wave_id = f"wave-{len(self.worker_waves) + 1}"
        self.worker_waves[wave_id] = {
            "wave_id": wave_id,
            "mission_id": mission_id,
            "workspace_id": workspace_id,
            "idempotency_key": idempotency_key,
            "request_fingerprint": request_fingerprint,
            "correlation_id": correlation_id,
            "status": "admitted",
            "selected_agent_ids": [item["agent_id"] for item in agents],
            "estimated_tokens": sum(int(item.get("estimated_tokens") or 0) for item in agents),
            "result_summary": {},
            "stop_reason": None,
        }
        self.worker_wave_agents[wave_id] = {
            item["agent_id"]: {
                **copy.deepcopy(dict(item)),
                "wave_id": wave_id,
                "mission_id": mission_id,
                "status": "reserved",
                "result_summary": {},
                "stop_reason": None,
            }
            for item in agents
        }
        return {"wave_id": wave_id, "status": "admitted", "replayed": False}

    async def claim_worker_wave_agent(self, *, workspace_id, mission_id, wave_id, agent_id):
        wave = self.worker_waves.get(wave_id)
        agent = (self.worker_wave_agents.get(wave_id) or {}).get(agent_id)
        if (
            wave is None or agent is None
            or wave["workspace_id"] != workspace_id or wave["mission_id"] != mission_id
        ):
            return {"claimed": False, "reason": "wave_agent_not_found"}
        if agent["status"] != "reserved":
            return {"claimed": False, "reason": "wave_agent_already_claimed"}
        agent["status"] = "running"
        wave["status"] = "running"
        return {"claimed": True, "wave_id": wave_id, "agent_id": agent_id}

    async def finish_worker_wave_agent(
        self, *, workspace_id, mission_id, wave_id, agent_id, status,
        result_summary=None, stop_reason=None,
    ):
        wave = self.worker_waves.get(wave_id)
        agent = (self.worker_wave_agents.get(wave_id) or {}).get(agent_id)
        if (
            wave is None or agent is None
            or wave["workspace_id"] != workspace_id or wave["mission_id"] != mission_id
        ):
            return {"acknowledged": False}
        agent["status"] = status
        agent["result_summary"] = copy.deepcopy(dict(result_summary or {}))
        agent["stop_reason"] = stop_reason
        return {"acknowledged": True, "status": status}

    async def finalize_worker_wave(
        self, *, workspace_id, mission_id, wave_id, result_summary=None, stop_reason=None
    ):
        wave = self.worker_waves.get(wave_id)
        if wave is None or wave["workspace_id"] != workspace_id or wave["mission_id"] != mission_id:
            return {"status": "unknown"}
        statuses = [item["status"] for item in (self.worker_wave_agents.get(wave_id) or {}).values()]
        if any(status == "outcome_unknown" for status in statuses):
            status = "needs_reconciliation"
        elif any(status in {"failed", "not_started"} for status in statuses):
            status = "failed"
        elif statuses and all(status == "completed" for status in statuses):
            status = "completed"
        else:
            status = "partial"
        wave["status"] = status
        wave["result_summary"] = copy.deepcopy(dict(result_summary or {}))
        wave["stop_reason"] = stop_reason
        return {"status": status, "wave_id": wave_id}

    async def get_worker_wave(self, *, workspace_id, mission_id, wave_id):
        wave = self.worker_waves.get(wave_id)
        if wave is None or wave["workspace_id"] != workspace_id or wave["mission_id"] != mission_id:
            return None
        output = copy.deepcopy(wave)
        output["agents"] = [
            copy.deepcopy(item)
            for item in (self.worker_wave_agents.get(wave_id) or {}).values()
        ]
        return output


class FakeNativeAdapter:
    max_concurrency = 1
    timeout_seconds = 5.0

    def __init__(self, engine_id, summary, capability="research.analyze"):
        self.engine_id = engine_id
        self.capabilities = frozenset({capability})
        self.summary = summary
        self.calls = []

    async def invoke(self, context):
        self.calls.append(context)
        return EngineContribution(
            engine_id=self.engine_id,
            capability=context.capability,
            task_id=context.task_id,
            mission_id=context.mission_id,
            workspace_id=context.workspace_id,
            status="completed",
            summary=self.summary,
            findings=(f"{self.engine_id} finding",),
            recommendations=(f"{self.engine_id} recommendation",),
            evidence=({"ref": f"source:{self.engine_id}"},),
            confidence=0.84,
            source_metadata={"providers": ["test-provider"], "usage_tokens": 125},
            correlation_id=context.correlation_id,
        )


async def _prepare_pending_engine_question(store, reviewer, *, default_timeout_seconds=5.0):
    registry = AdapterRegistry()
    researcher = FakeNativeAdapter("content_intelligence", "Research completed with evidence.")
    registry.register(researcher)
    registry.register(reviewer)
    runtime = MissionOrchestrationRuntime(
        store=store,
        adapters=registry,
        task_state_callback=lambda *args: None,
        default_timeout_seconds=default_timeout_seconds,
    )
    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        capability="research.analyze",
        idempotency_key="assign-replay-test",
        correlation_id="corr-replay-test",
    )
    approved_at = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-1",
        approved_at=approved_at,
        idempotency_key=f"director-task-approval:{store.task_id}:{approved_at.isoformat()}",
        correlation_id="corr-replay-test",
    )
    await runtime.execute_approved_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        objective="Research the approved task.",
        inputs={"topic": "workspace growth"},
        operator_id="operator-1",
        idempotency_prefix="execute-replay-test",
        correlation_id="corr-replay-test",
    )
    await runtime.ask_engine(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        actor_engine_id="content_intelligence",
        recipient_engine_id="meta_engine",
        question="Independently challenge the source quality.",
        message_id="question-1",
        idempotency_key="question-event-1",
        correlation_id="corr-replay-test",
        round_number=1,
        context="Compare the cited evidence with the finding.",
        recipient_capability="review.analyze",
    )
    return runtime, researcher


@pytest.mark.asyncio
async def test_engine_question_and_answer_replays_do_not_invoke_adapters_again():
    store = MemoryMissionStore()
    reviewer = FakeNativeAdapter(
        "meta_engine", "Independent review supports the finding.", capability="review.analyze"
    )
    runtime, _ = await _prepare_pending_engine_question(store, reviewer)

    replayed_question = await runtime.ask_engine(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        actor_engine_id="content_intelligence",
        recipient_engine_id="meta_engine",
        question="Independently challenge the source quality.",
        message_id="question-1",
        idempotency_key="question-event-1",
        correlation_id="corr-replay-test",
        round_number=1,
        context="Compare the cited evidence with the finding.",
        recipient_capability="review.analyze",
    )
    assert replayed_question.version == store.row["version"]
    assert sum(event["event_type"] == "engine.question.asked" for event in store.events) == 1

    with pytest.raises(MissionRuntimeConflict, match="engine_question_message_id_already_used"):
        await runtime.ask_engine(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            actor_engine_id="content_intelligence",
            recipient_engine_id="meta_engine",
            question="A different question under the same message identity.",
            message_id="question-1",
            idempotency_key="question-event-1",
            correlation_id="corr-replay-test",
            round_number=1,
            context="Compare the cited evidence with the finding.",
            recipient_capability="review.analyze",
        )

    answer = await runtime.answer_engine_question(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        question_message_id="question-1",
        answer_message_id="answer-1",
        correlation_id="corr-replay-test",
        idempotency_prefix="answer-event-1",
    )
    assert answer.summary == "Independent review supports the finding."
    assert len(reviewer.calls) == 1
    assert sum(event["event_type"] == "engine.answer.dispatching" for event in store.events) == 1
    assert sum(event["event_type"] == "engine.answer.received" for event in store.events) == 1

    replayed_answer = await runtime.answer_engine_question(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        question_message_id="question-1",
        answer_message_id="answer-1",
        correlation_id="corr-replay-test",
        idempotency_prefix="answer-event-1",
    )
    assert replayed_answer.summary == answer.summary
    assert replayed_answer.source_metadata["replayed"] is True
    assert len(reviewer.calls) == 1
    assert sum(event["event_type"] == "engine.answer.received" for event in store.events) == 1

    with pytest.raises(MissionTaskNotReady, match="engine_question_not_pending"):
        await runtime.answer_engine_question(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            question_message_id="question-1",
            answer_message_id="answer-2",
            correlation_id="corr-replay-test",
            idempotency_prefix="answer-event-2",
        )
    assert len(reviewer.calls) == 1


@pytest.mark.asyncio
async def test_engine_answer_timeout_persists_dispatch_marker_and_holds_retry():
    import asyncio

    class SlowAdapter(FakeNativeAdapter):
        async def invoke(self, context):
            self.calls.append(context)
            await asyncio.sleep(1)
            raise AssertionError("timeout should cancel the adapter invocation")

    store = MemoryMissionStore()
    reviewer = SlowAdapter(
        "meta_engine", "This answer must not be replayed.", capability="review.analyze"
    )
    runtime, _ = await _prepare_pending_engine_question(
        store, reviewer, default_timeout_seconds=0.01
    )

    with pytest.raises(asyncio.TimeoutError):
        await runtime.answer_engine_question(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            question_message_id="question-1",
            answer_message_id="answer-timeout",
            correlation_id="corr-replay-test",
            idempotency_prefix="answer-timeout",
        )

    assert len(reviewer.calls) == 1
    assert sum(event["event_type"] == "engine.answer.dispatching" for event in store.events) == 1
    assert not any(event["event_type"] == "engine.answer.received" for event in store.events)

    with pytest.raises(MissionTaskNotReady, match="engine_answer_outcome_unknown"):
        await runtime.answer_engine_question(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            question_message_id="question-1",
            answer_message_id="answer-timeout",
            correlation_id="corr-replay-test",
            idempotency_prefix="answer-timeout",
        )
    assert len(reviewer.calls) == 1
    assert "question-1" in store.row["state_snapshot"]["pending_questions"]

    reconciled = await runtime.reconcile_engine_question(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        question_message_id="question-1",
        resolution="answered",
        operator_id="operator-1",
        reason="Operator resolved the timed-out answer from external evidence.",
        answer="The timeout was resolved externally without re-dispatching.",
        idempotency_key="reconcile-timeout-answer",
        correlation_id="corr-replay-test",
    )
    assert "question-1" not in reconciled.state_snapshot["pending_questions"]
    assert len(reviewer.calls) == 1

    with pytest.raises(MissionTaskNotReady, match="engine_answer_outcome_unknown"):
        await runtime.answer_engine_question(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            question_message_id="question-1",
            answer_message_id="answer-timeout",
            correlation_id="corr-replay-test",
            idempotency_prefix="answer-timeout",
        )
    assert len(reviewer.calls) == 1


@pytest.mark.asyncio
async def test_engine_question_reconciliation_records_operator_answer_without_dispatch():
    store = MemoryMissionStore()
    reviewer = FakeNativeAdapter(
        "meta_engine", "This adapter must not be called.", capability="review.analyze"
    )
    runtime, _ = await _prepare_pending_engine_question(store, reviewer)

    updated = await runtime.reconcile_engine_question(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        question_message_id="question-1",
        resolution="answered",
        operator_id="operator-1",
        reason="External verification completed and evidence checked by the operator.",
        answer="The source quality was verified externally.",
        idempotency_key="reconcile-question-1",
        correlation_id="corr-reconcile-test",
    )

    assert "question-1" not in updated.state_snapshot["pending_questions"]
    assert len(reviewer.calls) == 0
    event = next(event for event in store.events if event["event_type"] == "engine.question.reconciled")
    assert event["actor_type"] == "operator"
    assert event["actor_id"] == "operator-1"
    assert event["payload"]["resolution"] == "answered"
    assert event["payload"]["answer"] == "The source quality was verified externally."
    assert updated.state_snapshot["reconciled_questions"][-1]["operator_id"] == "operator-1"

    replayed = await runtime.reconcile_engine_question(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        question_message_id="question-1",
        resolution="answered",
        operator_id="operator-1",
        reason="External verification completed and evidence checked by the operator.",
        answer="The source quality was verified externally.",
        idempotency_key="reconcile-question-1",
        correlation_id="corr-reconcile-test",
    )
    assert replayed.version == store.row["version"]
    assert sum(event["event_type"] == "engine.question.reconciled" for event in store.events) == 1
    assert len(reviewer.calls) == 0

    with pytest.raises(MissionRuntimeConflict, match="engine_question_reconciliation_conflict"):
        await runtime.reconcile_engine_question(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            question_message_id="question-1",
            resolution="abandoned",
            operator_id="operator-1",
            reason="A different outcome under the same question identity.",
            idempotency_key="reconcile-question-1",
            correlation_id="corr-reconcile-test",
        )
    assert len(reviewer.calls) == 0


@pytest.mark.asyncio
async def test_engine_question_reconciliation_can_abandon_without_answer():
    store = MemoryMissionStore()
    reviewer = FakeNativeAdapter(
        "meta_engine", "This adapter must not be called.", capability="review.analyze"
    )
    runtime, _ = await _prepare_pending_engine_question(store, reviewer)

    updated = await runtime.reconcile_engine_question(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        question_message_id="question-1",
        resolution="abandoned",
        operator_id="operator-1",
        reason="The external provider is permanently unavailable for this question.",
        idempotency_key="abandon-question-1",
        correlation_id="corr-reconcile-test",
    )

    assert "question-1" not in updated.state_snapshot["pending_questions"]
    assert len(reviewer.calls) == 0
    event = next(event for event in store.events if event["event_type"] == "engine.question.reconciled")
    assert event["payload"]["resolution"] == "abandoned"
    assert event["payload"]["answer"] == ""
    assert updated.state_snapshot["reconciled_questions"][-1]["resolution"] == "abandoned"

    with pytest.raises(MissionTransitionRejected, match="question_reconciliation_answer_required"):
        await runtime.reconcile_engine_question(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            question_message_id="question-1",
            resolution="answered",
            operator_id="operator-1",
            reason="Answered without providing an answer.",
            idempotency_key="bad-answer-question-1",
            correlation_id="corr-reconcile-test",
        )


@pytest.mark.asyncio
async def test_engine_question_reconciliation_can_time_out_without_dispatch():
    store = MemoryMissionStore()
    reviewer = FakeNativeAdapter(
        "meta_engine", "This adapter must not be called.", capability="review.analyze"
    )
    runtime, _ = await _prepare_pending_engine_question(store, reviewer)

    updated = await runtime.reconcile_engine_question(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        question_message_id="question-1",
        resolution="timed_out",
        operator_id="operator-1",
        reason="Question exceeded its response window.",
        timeout_at="2026-11-19T12:05:00+00:00",
        idempotency_key="timeout-question-1",
        correlation_id="corr-timeout-test",
    )

    assert "question-1" not in updated.state_snapshot["pending_questions"]
    assert len(reviewer.calls) == 0
    event = next(
        event for event in store.events
        if event["event_type"] == "engine.question.reconciled"
    )
    assert event["payload"]["resolution"] == "timed_out"
    assert event["payload"]["timeout_at"] == "2026-11-19T12:05:00+00:00"
    assert event["payload"]["answer"] == ""
    reconciled = updated.state_snapshot["reconciled_questions"][-1]
    assert reconciled["resolution"] == "timed_out"
    assert reconciled["automatic_retry_permitted"] is False

    with pytest.raises(
        MissionTransitionRejected, match="question_reconciliation_timeout_required"
    ):
        await runtime.reconcile_engine_question(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            question_message_id="question-1",
            resolution="timed_out",
            operator_id="operator-1",
            reason="No timeout provided.",
            idempotency_key="timeout-question-1-missing",
            correlation_id="corr-timeout-test",
        )


@pytest.mark.asyncio
async def test_meta_engine_adapter_uses_fresh_read_only_snapshot_and_marks_stale_data_partial():
    class FakeMetaEngine:
        def __init__(self, timestamp):
            self.timestamp = timestamp
            self.calls = 0

        def get_status(self):
            self.calls += 1
            return {
                "timestamp": self.timestamp,
                "overall": "degraded",
                "health_score": 62.0,
                "risk_score": 31.0,
                "active_incidents": 2,
                "monitoring": {"running": True},
                "engines": {
                    "job_service": {"status": "degraded", "health_score": 55.0},
                    "content_engine": {"status": "healthy", "health_score": 90.0},
                },
            }

    now = datetime.now(timezone.utc).isoformat()
    engine = FakeMetaEngine(now)
    adapter = MetaEngineMissionAdapter(engine)
    context = MissionTaskContext(
        task_id="meta-task",
        mission_id="meta-mission",
        workspace_id=None,
        capability="platform.health.snapshot",
        objective="Review the platform health snapshot.",
        inputs={},
        correlation_id="meta-correlation",
        scope_type="platform",
    )
    result = await adapter.invoke(context)
    assert result.status == "completed"
    assert result.engine_id == "meta_engine"
    assert result.authority == "none"
    assert result.source_metadata["recovery_invoked"] is False
    assert result.evidence[0]["ref"].startswith("meta_engine:snapshot:")
    assert any(item.startswith("job_service: degraded") for item in result.findings)
    assert engine.calls == 1

    stale = MetaEngineMissionAdapter(FakeMetaEngine("2020-01-01T00:00:00+00:00"))
    stale_result = await stale.invoke(context)
    assert stale_result.status == "partial"
    assert stale_result.source_metadata["freshness_window_seconds"] == 300


@pytest.mark.asyncio
async def test_atomic_approval_failure_leaves_task_and_mission_journal_unchanged():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    registry.register(FakeNativeAdapter("content_intelligence", "Test adapter result."))
    runtime = MissionOrchestrationRuntime(store=store, adapters=registry)
    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        capability="research.analyze",
        idempotency_key="assign-atomic-failure",
        correlation_id="corr-atomic-failure",
    )
    before_row = copy.deepcopy(store.row)
    before_task = copy.deepcopy(store.task)
    before_events = copy.deepcopy(store.events)
    store.fail_atomic_approval = True

    with pytest.raises(RuntimeError, match="simulated_atomic_approval_rpc_failure"):
        await runtime.approve_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            operator_id="operator-failure",
            approved_at=datetime(2026, 11, 19, 12, 20, tzinfo=timezone.utc),
            idempotency_key="approval-failure",
            correlation_id="corr-atomic-failure",
        )

    assert store.task == before_task
    assert store.row == before_row
    assert store.events == before_events


@pytest.mark.asyncio
async def test_native_engine_execution_requires_persisted_approval_and_records_full_lifecycle():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    researcher = FakeNativeAdapter("content_intelligence", "Research completed with evidence.")
    reviewer = FakeNativeAdapter("meta_engine", "Independent review supports the finding.", capability="review.analyze")
    registry.register(researcher)
    registry.register(reviewer)
    task_state_changes = []
    runtime = MissionOrchestrationRuntime(
        store=store,
        adapters=registry,
        task_state_callback=lambda task_id, status, result, error: task_state_changes.append((task_id, status)),
    )

    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        capability="research.analyze",
        idempotency_key="assign-1",
        correlation_id="corr-runtime-1",
    )

    approved_at = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-1",
        approved_at=approved_at,
        idempotency_key=f"director-task-approval:{store.task_id}:{approved_at.isoformat()}",
        correlation_id="corr-runtime-1",
    )
    assert store.task["status"] == "approved"
    assert store.task["payload"]["approved_by"] == "operator-1"
    assert store.task["payload"]["approved_at"] == approved_at.isoformat()
    assert store.row["state_snapshot"]["task_status"][store.task_id] == "approved"

    # Simulate a lost RPC response: process memory generates a new timestamp,
    # but runtime recovers the original durable actor/timestamp/event.
    approved_event_count = sum(event["event_type"] == "task.approved" for event in store.events)
    replayed = await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-1",
        approved_at=datetime(2026, 11, 19, 12, 5, tzinfo=timezone.utc),
        idempotency_key="retry-with-new-request-timestamp",
        correlation_id="corr-runtime-1",
    )
    assert replayed.version == store.row["version"]
    assert sum(event["event_type"] == "task.approved" for event in store.events) == approved_event_count == 1
    with pytest.raises(MissionTaskNotReady, match="canonical_approval_provenance_conflict"):
        await runtime.approve_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            operator_id="operator-2",
            approved_at=approved_at,
            idempotency_key="conflicting-operator",
            correlation_id="corr-runtime-1",
        )

    result = await runtime.execute_approved_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        objective="Research the approved task.",
        inputs={"topic": "workspace growth"},
        operator_id="operator-1",
        idempotency_prefix="execute-1",
        correlation_id="corr-runtime-1",
    )
    assert result.status == "completed"
    started_event = next(event for event in store.events if event["event_type"] == "task.started")
    assert started_event["actor_type"] == "operator"
    assert started_event["actor_id"] == "operator-1"
    assert started_event["payload"]["requested_by"] == "operator-1"
    assert len(researcher.calls) == 1
    assert store.task["status"] == "completed"
    assert store.row["state_snapshot"]["task_results"][store.task_id]["summary"] == result.summary
    assert not any(event["event_type"] == "engine.call.completed" for event in store.events)
    assert store.row["state_snapshot"]["budget"]["provider_calls"] == 1
    with pytest.raises(MissionTaskNotReady, match="canonical_director_approval_not_persisted"):
        await runtime.execute_approved_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            engine_id="content_intelligence",
            objective="Do not execute a completed task again.",
            inputs={},
            idempotency_prefix="execute-duplicate",
            correlation_id="corr-runtime-1",
        )
    assert len(researcher.calls) == 1

    await runtime.ask_engine(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        actor_engine_id="content_intelligence",
        recipient_engine_id="meta_engine",
        question="Independently challenge the source quality.",
        message_id="question-1",
        idempotency_key="question-event-1",
        correlation_id="corr-runtime-1",
        round_number=1,
        context="Compare the cited evidence with the finding.",
        recipient_capability="review.analyze",
    )
    answer = await runtime.answer_engine_question(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        question_message_id="question-1",
        answer_message_id="answer-1",
        correlation_id="corr-runtime-1",
        idempotency_prefix="answer-event-1",
    )
    assert answer.engine_id == "meta_engine"
    assert len(reviewer.calls) == 1
    assert reviewer.calls[0].capability == "review.analyze"
    assert store.row["state_snapshot"]["pending_questions"] == {}
    task_evidence = store.row["state_snapshot"]["task_results"][store.task_id]["evidence_refs"]
    assert "source:content_intelligence" in task_evidence
    assert "source:meta_engine" in task_evidence

    verification_authority, verification_registry = attach_verification_source(
        runtime, store
    )
    verification_record = independent_verification(
        store,
        verification_id="verification-record-1",
        authority=verification_authority,
    )
    verification_registry.add_verification(verification_record)
    await runtime.verify_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        verification_ref="director-verification-1",
        actor_id="operator-runtime-test",
        idempotency_key="verify-1",
        correlation_id="corr-runtime-1",
        verification=verification_record,
    )
    assert store.task["status"] == "verified"
    verification_event = next(event for event in store.events if event["event_type"] == "task.verified")
    assert verification_event["actor_type"] == "operator"
    assert verification_event["actor_id"] == "operator-runtime-test"
    assert verification_event["payload"]["verification_provenance"] == "independent_verifier"
    assert verification_event["payload"]["verification_attested_by"] == "operator-runtime-test"
    assert verification_event["payload"]["verification_verifier_id"] == "independent-reviewer"
    verified_result = store.row["state_snapshot"]["task_results"][store.task_id]
    assert verified_result["verification_provenance"] == "independent_verifier"
    assert verified_result["verification_ref"] == "director-verification-1"
    assert verified_result["verification_attested_by"] == "operator-runtime-test"
    assert verified_result["verification_verifier_id"] == "independent-reviewer"
    assert verified_result["summary"] == result.summary
    assert verified_result["evidence_refs"] == task_evidence
    assert [status for _, status in task_state_changes] == ["approved", "executing", "completed", "verified"]

    saved_events = copy.deepcopy(store.events)
    store.events = []
    with pytest.raises(MissionTransitionRejected) as rejected:
        await runtime.complete_mission(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            idempotency_key="mission-complete-degraded",
            correlation_id="corr-runtime-1",
        )
    assert str(rejected.value).startswith("mission_health_not_healthy:")
    store.events = saved_events

    completed = await runtime.complete_mission(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        idempotency_key="mission-complete-1",
        correlation_id="corr-runtime-1",
    )
    assert completed.status == "completed"

    event_count = len(store.events)
    health = await runtime.assess_mission_health(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
    )
    assert health.classification == "HEALTHY"
    assert health.read_only is True
    assert health.automatic_retry_permitted is False
    assert health.execution_authority_granted is False
    assert len(store.events) == event_count

    stale_health = await runtime.assess_mission_health(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        expected_version=completed.version + 1,
    )
    assert stale_health.classification == "UNESTABLISHED"
    assert "canonical_snapshot_identity_or_version_invalid" in stale_health.reason_codes

    event_types = [event["event_type"] for event in store.events]
    assert "task.started" in event_types
    assert "engine.evidence.submitted" in event_types
    assert "task.completed" in event_types
    assert "engine.question.asked" in event_types
    assert "engine.answer.received" in event_types
    assert "task.verified" in event_types
    assert event_types[-1] == "mission.completed"


@pytest.mark.asyncio
async def test_completed_task_execution_replays_persisted_result_without_redispatch():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    adapter = FakeNativeAdapter("content_intelligence", "Research completed with evidence.")
    registry.register(adapter)
    runtime = MissionOrchestrationRuntime(
        store=store,
        adapters=registry,
        task_state_callback=lambda *args: None,
    )
    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        capability="research.analyze",
        idempotency_key="assign-replay",
        correlation_id="corr-replay",
    )
    approved_at = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-replay",
        approved_at=approved_at,
        idempotency_key=f"director-task-approval:{store.task_id}:{approved_at.isoformat()}",
        correlation_id="corr-replay",
    )
    first = await runtime.execute_approved_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        objective="Research the approved task.",
        inputs={"topic": "workspace growth"},
        operator_id="operator-replay",
        idempotency_prefix="execute-replay",
        correlation_id="corr-replay",
    )
    assert first.status == "completed"
    assert len(adapter.calls) == 1
    durable_version = store.row["version"]
    durable_events = len(store.events)

    replayed = await runtime.execute_approved_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        objective="Research the approved task.",
        inputs={"topic": "workspace growth"},
        operator_id="operator-replay",
        idempotency_prefix="execute-replay",
        correlation_id="corr-replay-retry",
    )

    assert replayed.status == "completed"
    assert replayed.engine_id == "content_intelligence"
    assert replayed.capability == "research.analyze"
    assert replayed.summary == first.summary
    assert tuple(replayed.findings) == tuple(first.findings)
    assert replayed.confidence == first.confidence
    assert replayed.source_metadata["replayed"] is True
    assert tuple(replayed.evidence) == ({"ref": "source:content_intelligence"},)
    # A retry must never invoke the adapter or append a second attempt.
    assert len(adapter.calls) == 1
    assert len(store.events) == durable_events
    assert store.row["version"] == durable_version


@pytest.mark.asyncio
async def test_completed_task_execution_replay_rejects_changed_attempt_engine():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    researcher = FakeNativeAdapter("content_intelligence", "Research completed with evidence.")
    other_engine = FakeNativeAdapter("meta_engine", "A different specialist result.")
    registry.register(researcher)
    registry.register(other_engine)
    runtime = MissionOrchestrationRuntime(
        store=store,
        adapters=registry,
        task_state_callback=lambda *args: None,
    )
    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        capability="research.analyze",
        idempotency_key="assign-replay-conflict",
        correlation_id="corr-replay-conflict",
    )
    approved_at = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-replay",
        approved_at=approved_at,
        idempotency_key=f"director-task-approval:{store.task_id}:{approved_at.isoformat()}",
        correlation_id="corr-replay-conflict",
    )
    await runtime.execute_approved_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        objective="Research the approved task.",
        inputs={},
        operator_id="operator-replay",
        idempotency_prefix="execute-replay-conflict",
        correlation_id="corr-replay-conflict",
    )
    assert len(researcher.calls) == 1

    with pytest.raises(MissionRuntimeConflict, match="execution_attempt_identity_already_used"):
        await runtime.execute_approved_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            engine_id="meta_engine",
            objective="Attempt the same identity with another engine.",
            inputs={},
            operator_id="operator-replay",
            idempotency_prefix="execute-replay-conflict",
            correlation_id="corr-replay-conflict",
        )
    assert len(researcher.calls) == 1
    assert other_engine.calls == []


@pytest.mark.asyncio
async def test_unresolved_task_execution_retry_is_not_replayed_as_success():
    class RaisingAdapter(FakeNativeAdapter):
        async def invoke(self, context):
            self.calls.append(context)
            raise RuntimeError("simulated_transport_disconnect_after_dispatch")

    store = MemoryMissionStore()
    registry = AdapterRegistry()
    adapter = RaisingAdapter("content_intelligence", "This adapter must not return.")
    registry.register(adapter)
    runtime = MissionOrchestrationRuntime(
        store=store,
        adapters=registry,
        task_state_callback=lambda *args: None,
        default_timeout_seconds=1.0,
    )
    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        capability="research.analyze",
        idempotency_key="assign-unresolved-replay",
        correlation_id="corr-unresolved-replay",
    )
    approved_at = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-unresolved",
        approved_at=approved_at,
        idempotency_key=f"director-task-approval:{store.task_id}:{approved_at.isoformat()}",
        correlation_id="corr-unresolved-replay",
    )
    with pytest.raises(RuntimeError, match="simulated_transport_disconnect_after_dispatch"):
        await runtime.execute_approved_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            engine_id="content_intelligence",
            objective="Dispatch once and lose the response.",
            inputs={},
            operator_id="operator-unresolved",
            idempotency_prefix="execute-unresolved-replay",
            correlation_id="corr-unresolved-replay",
            timeout_seconds=1.0,
        )
    assert store.task["status"] == "executing"

    # The same identity has a durable start but no completion, so it must never
    # be answered as a successful replay and must not be dispatched again.
    with pytest.raises(MissionTaskNotReady, match="canonical_director_approval_not_persisted"):
        await runtime.execute_approved_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            engine_id="content_intelligence",
            objective="Dispatch once and lose the response.",
            inputs={},
            operator_id="operator-unresolved",
            idempotency_prefix="execute-unresolved-replay",
            correlation_id="corr-unresolved-replay",
            timeout_seconds=1.0,
        )
    assert len(adapter.calls) == 1
    assert not any(event["event_type"] == "task.completed" for event in store.events)


@pytest.mark.asyncio
async def test_native_engine_invocation_timeout_preserves_uncertain_attempt_without_hanging():
    import asyncio

    class SlowAdapter(FakeNativeAdapter):
        async def invoke(self, context):
            self.calls.append(context)
            await asyncio.sleep(1)
            raise AssertionError("timeout should cancel native adapter invocation")

    store = MemoryMissionStore()
    registry = AdapterRegistry()
    slow = SlowAdapter("content_intelligence", "This should never return.")
    registry.register(slow)
    runtime = MissionOrchestrationRuntime(
        store=store,
        adapters=registry,
        task_state_callback=lambda *args: None,
        default_timeout_seconds=0.01,
    )
    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        capability="research.analyze",
        idempotency_key="assign-timeout",
        correlation_id="corr-timeout",
    )
    approved_at = datetime(2026, 11, 19, 12, 10, tzinfo=timezone.utc)
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-timeout",
        approved_at=approved_at,
        idempotency_key=f"director-task-approval:{store.task_id}:{approved_at.isoformat()}",
        correlation_id="corr-timeout",
    )

    with pytest.raises(asyncio.TimeoutError):
        await runtime.execute_approved_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            engine_id="content_intelligence",
            objective="Exercise the bounded invocation timeout.",
            inputs={},
            operator_id="operator-timeout",
            idempotency_prefix="execute-timeout",
            correlation_id="corr-timeout",
            timeout_seconds=0.01,
        )

    started_event = next(event for event in store.events if event["event_type"] == "task.started")
    assert started_event["actor_type"] == "operator"
    assert started_event["actor_id"] == "operator-timeout"
    assert len(slow.calls) == 1
    assert store.task["status"] == "executing"
    assert store.row["state_snapshot"]["task_status"][store.task_id] == "executing"
    assert not any(event["event_type"] == "task.failed" for event in store.events)
    assert not any(event["event_type"] == "task.completed" for event in store.events)
    with pytest.raises(MissionTaskNotReady, match="canonical_director_approval_not_persisted"):
        await runtime.execute_approved_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            engine_id="content_intelligence",
            objective="A timed-out task must not be blindly re-dispatched.",
            inputs={},
            operator_id="operator-timeout",
            idempotency_prefix="execute-timeout-retry",
            correlation_id="corr-timeout",
            timeout_seconds=0.01,
        )
    assert len(slow.calls) == 1


@pytest.mark.asyncio
async def test_runtime_cannot_assign_task_to_unregistered_engine_or_cross_workspace():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    registry.register(FakeNativeAdapter("content_intelligence", "Research completed."))
    runtime = MissionOrchestrationRuntime(store=store, adapters=registry)

    with pytest.raises(KeyError, match="native_engine_adapter_unavailable"):
        await runtime.assign_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            engine_id="unknown_engine",
            capability="research.analyze",
            idempotency_key="assign-unknown",
            correlation_id="corr-runtime-2",
        )

    with pytest.raises(MissionRuntimeNotFound, match="workspace_mission_not_found"):
        await runtime.assign_task(
            mission_id=store.mission_id,
            workspace_id="another-workspace",
            task_id=store.task_id,
            engine_id="content_intelligence",
            capability="research.analyze",
            idempotency_key="assign-cross-tenant",
            correlation_id="corr-runtime-2",
        )



def test_mission_runtime_store_reads_canonical_task_only_with_workspace_and_mission_scope():
    from types import SimpleNamespace

    class Query:
        def __init__(self, owner, table):
            self.owner = owner
            self.table = table
            self.filters = []
            self.limit_value = None

        def select(self, *args, **kwargs):
            return self

        def eq(self, key, value):
            self.filters.append((key, value))
            return self

        def limit(self, value):
            self.limit_value = value
            return self

        def execute(self):
            row = self.owner.rows.get(self.table)
            if row is None or any(row.get(key) != value for key, value in self.filters):
                return SimpleNamespace(data=[])
            return SimpleNamespace(data=[copy.deepcopy(row)])

    class Supabase:
        def __init__(self):
            self.rows = {
                "director_tasks": {
                    "id": "task-store-runtime",
                    "workspace_id": "workspace-store-runtime",
                    "scope_type": "workspace",
                    "status": "approved",
                    "payload": {
                        "id": "task-store-runtime",
                        "workspace_id": "workspace-store-runtime",
                        "scope_type": "workspace",
                        "mission_id": "mission-store-runtime",
                        "status": "approved",
                        "approved_by": "operator-1",
                    },
                }
            }

        def table(self, name):
            return Query(self, name)

    class Backend:
        def __init__(self):
            self.supabase = Supabase()

        async def _execute_with_retry(self, operation, fn):
            return fn()

    async def run():
        store = MissionRuntimeStore(Backend())
        row = await store.get_workspace_task(
            task_id="task-store-runtime",
            workspace_id="workspace-store-runtime",
            mission_id="mission-store-runtime",
        )
        assert row["status"] == "approved"
        assert await store.get_workspace_task(
            task_id="task-store-runtime",
            workspace_id="different-workspace",
            mission_id="mission-store-runtime",
        ) is None
        assert await store.get_workspace_task(
            task_id="task-store-runtime",
            workspace_id="workspace-store-runtime",
            mission_id="different-mission",
        ) is None

    import asyncio
    asyncio.run(run())


def test_mission_runtime_store_lists_only_trusted_workspace_missions_with_bounded_pagination():
    from types import SimpleNamespace

    class Query:
        def __init__(self, owner):
            self.owner = owner
            self.filters = []
            self.limit_range = None
            self.orders = []

        def select(self, *args, **kwargs):
            self.selected = args[0]
            return self

        def eq(self, key, value):
            self.filters.append((key, value))
            return self

        def order(self, key, desc=False):
            self.orders.append((key, desc))
            return self

        def range(self, start, end):
            self.limit_range = (start, end)
            return self

        def execute(self):
            assert self.selected == (
                "mission_id,scope_type,workspace_id,plan_id,workspace_plan_id,task_ids,"
                "status,phase,version,created_at,updated_at"
            )
            assert self.filters == [("scope_type", "workspace"), ("workspace_id", "ws-owned")]
            assert self.orders == [("updated_at", True), ("mission_id", True)]
            assert self.limit_range == (0, 1)
            rows = [
                {"mission_id": "mission-new", "workspace_id": "ws-owned", "scope_type": "workspace", "workspace_plan_id": "wplan-new"},
                {"mission_id": "mission-old", "workspace_id": "ws-owned", "scope_type": "workspace", "workspace_plan_id": None},
                {"mission_id": "mission-foreign", "workspace_id": "ws-other", "scope_type": "workspace"},
            ]
            return SimpleNamespace(data=copy.deepcopy(rows[:2]))

    class Supabase:
        def table(self, name):
            assert name == "director_missions"
            return Query(self)

    class Backend:
        supabase = Supabase()

        async def _execute_with_retry(self, operation, fn):
            assert operation == "list Director missions for trusted workspace"
            return fn()

    async def run():
        store = MissionRuntimeStore(Backend())
        result = await store.list_workspace_missions(
            workspace_id="ws-owned", limit=1, offset=0
        )
        assert [row["mission_id"] for row in result["missions"]] == ["mission-new"]
        assert result["missions"][0]["workspace_plan_id"] == "wplan-new"
        assert result["has_more"] is True
        assert result["next_offset"] == 1
        with pytest.raises(ValueError, match="workspace_id_required"):
            await store.list_workspace_missions(workspace_id="", limit=1)
        with pytest.raises(ValueError, match="limit_out_of_range"):
            await store.list_workspace_missions(workspace_id="ws-owned", limit=101)

    import asyncio
    asyncio.run(run())


@pytest.mark.asyncio
async def test_condition_engine_adapter_is_workspace_verified_advisory_only():
    now = datetime.now(timezone.utc).isoformat()

    class FakeConditionEngine:
        def __init__(self):
            self.calls = []

        def calculate_brand_health(self, brand_id, *, emit_event=True, workspace_id=None):
            self.calls.append((brand_id, emit_event, workspace_id))
            return {
                "score": 74.5,
                "status": "stable",
                "components": {"engagement": {"combined": 72.0}},
                "observation_count": 4,
                "latest_observed_at": now,
                "observation_refs": [
                    {"ref": "condition-observation:obs-1", "post_id": "post-1", "observed_at": now}
                ],
            }

    engine = FakeConditionEngine()
    verifier_calls = []

    async def verify_brand(brand_id, workspace_id):
        verifier_calls.append((brand_id, workspace_id))
        return brand_id == "brand-owned" and workspace_id == "workspace-runtime-test"

    adapter = ConditionEngineMissionAdapter(
        engine=engine,
        brand_ownership_verifier=verify_brand,
    )
    context = MissionTaskContext(
        task_id="condition-task",
        mission_id="condition-mission",
        workspace_id="workspace-runtime-test",
        capability="calculate_brand_health",
        objective="Assess brand health using existing observations.",
        inputs={"brand_id": "brand-owned"},
        correlation_id="condition-correlation",
    )
    result = await adapter.invoke(context)

    assert result.status == "completed"
    assert result.engine_id == "condition_engine"
    assert result.side_effect_class == "internal_record"
    assert result.authority == "none"
    assert result.evidence[0]["ref"] == "condition-observation:obs-1"
    assert engine.calls == [("brand-owned", False, "workspace-runtime-test")]
    assert verifier_calls == [("brand-owned", "workspace-runtime-test")]

    denied = ConditionEngineMissionAdapter(
        engine=engine,
        brand_ownership_verifier=lambda brand_id, workspace_id: False,
    )
    with pytest.raises(PermissionError, match="brand_workspace_ownership_failed"):
        await denied.invoke(context)


def test_default_registry_requires_explicit_workspace_brand_verifier():
    class FakeConditionEngine:
        def calculate_brand_health(self, brand_id, *, emit_event=True, workspace_id=None):
            return {"score": 50, "status": "unknown", "observation_count": 0}

    class DirectorStore:
        async def brand_belongs_to_workspace(self, brand_id, workspace_id):
            return True

    class FakeMetaEngine:
        def get_status(self):
            return {"timestamp": datetime.now(timezone.utc).isoformat(), "overall": "nominal", "engines": {}}

    registry = build_default_adapter_registry(
        director_store=DirectorStore(),
        condition_engine=FakeConditionEngine(),
        meta_engine=FakeMetaEngine(),
    )
    descriptions = {item["engine_id"]: item for item in registry.describe()}
    assert set(descriptions) == {
        "content_intelligence", "content_drafting", "condition_engine",
        "independent_reviewer", "knowledge_base", "meta_engine",
    }
    assert descriptions["independent_reviewer"]["scope_type"] == "workspace"
    assert descriptions["independent_reviewer"]["authority"] == "none"
    assert descriptions["independent_reviewer"]["review_capabilities"] == ["review.evaluate"]
    assert descriptions["knowledge_base"]["scope_type"] == "workspace"
    assert descriptions["knowledge_base"]["authority"] == "none"
    assert "knowledge.retrieve_brand_material" in descriptions["knowledge_base"]["capabilities"]
    assert "platform.health.snapshot" in descriptions["meta_engine"]["capabilities"]
    assert "calculate_brand_health" in descriptions["condition_engine"]["capabilities"]
    assert descriptions["condition_engine"]["authority"] == "none"

    with pytest.raises(ValueError, match="director_store_brand_ownership_verifier_required"):
        build_default_adapter_registry(director_store=object(), condition_engine=FakeConditionEngine())



def test_condition_engine_brand_health_snapshot_is_locked_and_workspace_scoped(monkeypatch):
    import services.condition_engine.core as condition_core
    from services.condition_engine.models import Observation

    engine = condition_core.AutonomousConditionEngine(supabase_client=None)
    observation = Observation(
        post_id="post-condition-1",
        brand_id="brand-condition-1",
        likes=30,
        comments=5,
        shares=4,
        clicks=8,
        impressions=1000,
        reach=900,
        topic="education",
        metadata={"workspace_id": "workspace-condition-1"},
        correlation_id="condition-observation-1",
    ).normalize()
    engine._observations["brand-condition-1"].append(observation)

    published = []
    monkeypatch.setattr(condition_core, "_publish_event", lambda name, payload: published.append((name, payload)))

    health = engine.calculate_brand_health(
        "brand-condition-1",
        emit_event=False,
        workspace_id="workspace-condition-1",
    )
    assert health["observation_count"] == 1
    assert health["observation_refs"][0]["ref"] == "condition-observation:condition-observation-1"
    assert published == []

    engine.calculate_brand_health(
        "brand-condition-1",
        emit_event=True,
        workspace_id="workspace-condition-1",
    )
    assert published[-1][0] == "brand_health_updated"
    assert published[-1][1]["workspace_id"] == "workspace-condition-1"



def test_condition_engine_workspace_health_excludes_foreign_and_unattributed_observations_without_mutating_shared_state():
    import services.condition_engine.core as condition_core
    from services.condition_engine.models import Observation

    engine = condition_core.AutonomousConditionEngine(supabase_client=None)
    brand_id = "brand-workspace-isolation"
    rows = [
        Observation(post_id="post-a", brand_id=brand_id, likes=80, impressions=100,
                    metadata={"workspace_id": "workspace-a"}, correlation_id="obs-a").normalize(),
        Observation(post_id="post-b", brand_id=brand_id, likes=2, impressions=100,
                    metadata={"workspace_id": "workspace-b"}, correlation_id="obs-b").normalize(),
        Observation(post_id="post-legacy", brand_id=brand_id, likes=99, impressions=100,
                    metadata={}, correlation_id="obs-legacy").normalize(),
    ]
    engine._observations[brand_id].extend(rows)
    before_baselines = copy.deepcopy(engine._baselines)
    before_trends = copy.deepcopy(engine._trends)
    before_health = copy.deepcopy(engine._brand_health)

    result = engine.calculate_brand_health(
        brand_id, emit_event=False, workspace_id="workspace-a"
    )

    assert result["observation_count"] == 1
    assert [item["ref"] for item in result["observation_refs"]] == ["condition-observation:obs-a"]
    assert result["provenance_status"] == "workspace_metadata_matched"
    assert result["non_matching_workspace_observations_excluded"] == 2
    assert engine._baselines == before_baselines
    assert engine._trends == before_trends
    assert engine._brand_health == before_health


def test_condition_engine_workspace_health_fails_closed_for_unattributed_history():
    import services.condition_engine.core as condition_core
    from services.condition_engine.models import Observation

    engine = condition_core.AutonomousConditionEngine(supabase_client=None)
    brand_id = "brand-unattributed"
    engine._observations[brand_id].append(
        Observation(post_id="legacy-post", brand_id=brand_id, likes=12,
                    correlation_id="legacy-observation").normalize()
    )
    result = engine.calculate_brand_health(
        brand_id, emit_event=False, workspace_id="workspace-a"
    )
    assert result["status"] == "unknown"
    assert result["observation_count"] == 0
    assert result["observation_refs"] == []
    assert result["non_matching_workspace_observations_excluded"] == 1


@pytest.mark.asyncio
async def test_native_execution_rejects_dependencies_until_canonical_task_is_completed():
    store = MemoryMissionStore()
    dependency_id = "task-dependency"
    store.task["payload"]["depends_on"] = [dependency_id]
    original_get_task = store.get_workspace_task

    async def get_task_with_dependency(*, task_id, workspace_id, mission_id):
        if task_id == dependency_id:
            return {
                "id": dependency_id,
                "scope_type": "workspace",
                "workspace_id": workspace_id,
                "status": "approved",
                "payload": {
                    "id": dependency_id,
                    "mission_id": mission_id,
                    "workspace_id": workspace_id,
                    "status": "approved",
                },
            }
        return await original_get_task(
            task_id=task_id, workspace_id=workspace_id, mission_id=mission_id
        )

    store.get_workspace_task = get_task_with_dependency
    registry = AdapterRegistry()
    adapter = FakeNativeAdapter("content_intelligence", "Should not execute.")
    registry.register(adapter)
    runtime = MissionOrchestrationRuntime(
        store=store, adapters=registry, task_state_callback=lambda *args: None
    )
    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        capability="research.analyze",
        idempotency_key="assign-with-dependency",
        correlation_id="corr-dependency",
    )
    approved_at = datetime(2026, 11, 19, 12, 15, tzinfo=timezone.utc)
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-dependency",
        approved_at=approved_at,
        idempotency_key=f"director-task-approval:{store.task_id}:{approved_at.isoformat()}",
        correlation_id="corr-dependency",
    )

    with pytest.raises(MissionTaskNotReady, match="mission_dependency_not_completed"):
        await runtime.execute_approved_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            engine_id="content_intelligence",
            objective="Must wait for its dependency.",
            inputs={},
            idempotency_prefix="execute-with-dependency",
            correlation_id="corr-dependency",
        )
    assert adapter.calls == []


@pytest.mark.asyncio
async def test_runtime_cancels_pending_task_and_atomically_updates_canonical_status():
    store = MemoryMissionStore()
    callback_calls = []
    runtime = MissionOrchestrationRuntime(
        store=store,
        adapters=AdapterRegistry(),
        task_state_callback=lambda *args: callback_calls.append(args),
    )

    snapshot = await runtime.cancel_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-cancel",
        reason="Rejected by operator-cancel: evidence was insufficient",
        idempotency_key="cancel-pending-task",
        correlation_id="corr-cancel",
    )

    assert store.task["status"] == "cancelled"
    assert store.task["payload"]["status"] == "cancelled"
    assert store.task["payload"]["error"] == "Rejected by operator-cancel: evidence was insufficient"
    assert snapshot.state_snapshot["task_status"][store.task_id] == "cancelled"
    assert snapshot.status == "awaiting_review"
    assert store.events[-1]["event_type"] == "task.cancelled"
    assert callback_calls == [(
        store.task_id,
        "cancelled",
        None,
        "Rejected by operator-cancel: evidence was insufficient",
    )]


@pytest.mark.asyncio
async def test_runtime_refuses_to_cancel_task_after_execution_has_started():
    store = MemoryMissionStore()
    store.task["status"] = "executing"
    store.task["payload"]["status"] = "executing"
    runtime = MissionOrchestrationRuntime(
        store=store,
        adapters=AdapterRegistry(),
        task_state_callback=lambda *args: None,
    )

    with pytest.raises(MissionTaskNotReady, match="task_not_cancellable_from_canonical_status"):
        await runtime.cancel_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            operator_id="operator-cancel",
            reason="Too late to cancel",
            idempotency_key="cancel-executing-task",
            correlation_id="corr-cancel",
        )

    assert store.events == []
    assert store.task["status"] == "executing"


@pytest.mark.asyncio
async def test_atomic_approval_retry_rejects_durable_timestamp_provenance_mismatch():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    registry.register(FakeNativeAdapter("content_intelligence", "Test adapter result."))
    runtime = MissionOrchestrationRuntime(store=store, adapters=registry)
    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        capability="research.analyze",
        idempotency_key="assign-approval-timestamp-mismatch",
        correlation_id="corr-approval-timestamp-mismatch",
    )
    approved_at = datetime(2026, 11, 19, 12, 30, tzinfo=timezone.utc)
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-timestamp",
        approved_at=approved_at,
        idempotency_key=f"director-task-approval:{store.task_id}:{approved_at.isoformat()}",
        correlation_id="corr-approval-timestamp-mismatch",
    )

    approval_event = next(
        event for event in store.events if event["event_type"] == "task.approved"
    )
    approval_event["payload"]["approved_at"] = datetime(
        2026, 11, 19, 12, 31, tzinfo=timezone.utc
    ).isoformat()

    with pytest.raises(
        MissionTaskNotReady,
        match="canonical_approval_journal_provenance_conflict",
    ):
        await runtime.approve_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            operator_id="operator-timestamp",
            approved_at=datetime(2026, 11, 19, 12, 32, tzinfo=timezone.utc),
            idempotency_key="retry-after-timestamp-provenance-tamper",
            correlation_id="corr-approval-timestamp-mismatch",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("corruption", "expected_error"),
    [
        ("mission_snapshot", "canonical_approval_provenance_conflict"),
        ("missing_event", "canonical_approval_journal_provenance_conflict"),
        ("event_actor", "canonical_approval_journal_provenance_conflict"),
        ("task_actor", "canonical_approval_provenance_conflict"),
    ],
)
async def test_approval_retry_fails_closed_on_canonical_journal_disagreement(
    corruption, expected_error
):
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    registry.register(FakeNativeAdapter("content_intelligence", "Test adapter result."))
    runtime = MissionOrchestrationRuntime(store=store, adapters=registry)
    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        capability="research.analyze",
        idempotency_key=f"assign-reconcile-{corruption}",
        correlation_id=f"corr-reconcile-{corruption}",
    )
    approved_at = datetime(2026, 11, 19, 13, 15, tzinfo=timezone.utc)
    approval_key = f"director-task-approval:{store.task_id}:{approved_at.isoformat()}"
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-reconcile",
        approved_at=approved_at,
        idempotency_key=approval_key,
        correlation_id=f"corr-reconcile-{corruption}",
    )

    approval_event = next(
        event for event in store.events if event["event_type"] == "task.approved"
    )
    if corruption == "mission_snapshot":
        store.row["state_snapshot"]["task_status"][store.task_id] = "approval_required"
    elif corruption == "missing_event":
        store.events.remove(approval_event)
    elif corruption == "event_actor":
        approval_event["actor_id"] = "different-operator"
    elif corruption == "task_actor":
        store.task["payload"]["approved_by"] = "different-operator"

    before_task = copy.deepcopy(store.task)
    before_snapshot = copy.deepcopy(store.row["state_snapshot"])
    before_events = copy.deepcopy(store.events)

    with pytest.raises(MissionTaskNotReady, match=expected_error):
        await runtime.approve_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            operator_id="operator-reconcile",
            approved_at=datetime(2026, 11, 19, 13, 16, tzinfo=timezone.utc),
            idempotency_key="retry-after-canonical-journal-disagreement",
            correlation_id=f"corr-reconcile-{corruption}",
        )

    # Recovery is deliberately read-only: disagreement is surfaced, never
    # silently repaired or converted into a new operator approval.
    assert store.task == before_task
    assert store.row["state_snapshot"] == before_snapshot
    assert store.events == before_events



@pytest.mark.asyncio
async def test_concurrent_approvals_for_one_task_commit_exactly_one_operator_decision():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    registry.register(FakeNativeAdapter("content_intelligence", "Test adapter result."))
    runtime = MissionOrchestrationRuntime(store=store, adapters=registry)
    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        capability="research.analyze",
        idempotency_key="assign-concurrent-approval",
        correlation_id="corr-concurrent-approval",
    )

    approved_at_a = datetime(2026, 11, 19, 13, 0, tzinfo=timezone.utc)
    approved_at_b = datetime(2026, 11, 19, 13, 0, 1, tzinfo=timezone.utc)

    results = await asyncio.gather(
        runtime.approve_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            operator_id="operator-a",
            approved_at=approved_at_a,
            idempotency_key=f"director-task-approval:{store.task_id}:{approved_at_a.isoformat()}",
            correlation_id="corr-concurrent-approval-a",
        ),
        runtime.approve_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            operator_id="operator-b",
            approved_at=approved_at_b,
            idempotency_key=f"director-task-approval:{store.task_id}:{approved_at_b.isoformat()}",
            correlation_id="corr-concurrent-approval-b",
        ),
        return_exceptions=True,
    )

    successes = [item for item in results if not isinstance(item, Exception)]
    failures = [item for item in results if isinstance(item, Exception)]
    approval_events = [
        event for event in store.events if event["event_type"] == "task.approved"
    ]

    assert len(successes) == 1
    assert len(failures) == 1
    assert len(approval_events) == 1
    assert store.task["status"] == "approved"
    assert store.task["payload"]["approved_by"] in {"operator-a", "operator-b"}
    assert store.task["payload"]["approved_at"] in {
        approved_at_a.isoformat(),
        approved_at_b.isoformat(),
    }
    assert approval_events[0]["actor_id"] == store.task["payload"]["approved_by"]
    assert approval_events[0]["payload"]["approved_at"] == store.task["payload"]["approved_at"]


@pytest.mark.asyncio
async def test_concurrent_native_execution_dispatches_engine_only_once():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    entered = asyncio.Event()
    release = asyncio.Event()

    class BlockingNativeAdapter(FakeNativeAdapter):
        async def invoke(self, context):
            self.calls.append(context)
            entered.set()
            await release.wait()
            return EngineContribution(
                engine_id=self.engine_id,
                capability=context.capability,
                task_id=context.task_id,
                mission_id=context.mission_id,
                workspace_id=context.workspace_id,
                status="completed",
                summary="Single durable execution completed.",
                evidence=({"ref": "source:single-execution"},),
            )

    researcher = BlockingNativeAdapter("content_intelligence", "Single durable execution completed.")
    registry.register(researcher)
    runtime = MissionOrchestrationRuntime(
        store=store,
        adapters=registry,
        task_state_callback=lambda *_args: None,
    )
    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        capability="research.analyze",
        idempotency_key="assign-concurrent-exec",
        correlation_id="corr-concurrent-exec",
    )
    approved_at = datetime(2026, 11, 19, 13, 0, tzinfo=timezone.utc)
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-1",
        approved_at=approved_at,
        idempotency_key=f"director-task-approval:{store.task_id}:{approved_at.isoformat()}",
        correlation_id="corr-concurrent-exec",
    )

    first = asyncio.create_task(runtime.execute_approved_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        objective="Run the approved task once.",
        inputs={},
        operator_id="operator-1",
        idempotency_prefix="concurrent-exec-1",
        correlation_id="corr-concurrent-exec",
    ))
    await asyncio.wait_for(entered.wait(), timeout=2)

    with pytest.raises(MissionTaskNotReady, match="canonical_director_approval_not_persisted"):
        await runtime.execute_approved_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            engine_id="content_intelligence",
            objective="Attempt a concurrent duplicate.",
            inputs={},
            idempotency_prefix="concurrent-exec-2",
            correlation_id="corr-concurrent-exec",
        )

    release.set()
    result = await first
    assert result.status == "completed"
    assert len(researcher.calls) == 1
    assert store.task["status"] == "completed"
    assert [event["event_type"] for event in store.events].count("task.started") == 1
    assert [event["event_type"] for event in store.events].count("task.completed") == 1


def _recovery_task(status="executing"):
    return {
        "id": "task-recovery",
        "scope_type": "workspace",
        "workspace_id": "workspace-recovery",
        "status": status,
        "payload": {
            "scope_type": "workspace",
            "workspace_id": "workspace-recovery",
            "mission_id": "mission-recovery",
            "status": status,
        },
    }


def _recovery_event(event_type, key, *, created_at="2026-11-19T10:00:00+00:00", payload=None, event_id=None, actor_type=None, actor_id=None):
    return {
        "event_id": event_id or key,
        "mission_id": "mission-recovery",
        "scope_type": "workspace",
        "workspace_id": "workspace-recovery",
        "task_id": "task-recovery",
        "event_type": event_type,
        "actor_type": actor_type or ("operator" if event_type == "task.started" else "engine"),
        "actor_id": actor_id or ("operator-1" if event_type == "task.started" else "content_intelligence"),
        "idempotency_key": key,
        "created_at": created_at,
        "correlation_id": "corr-attempt-1",
        "payload": payload if payload is not None else ({"attempt_id": key[:-8], "engine_id": "content_intelligence", "capability": "research.analyze"} if event_type == "task.started" else {}),
    }


def test_recovery_assessment_classifies_approved_task_as_not_started():
    result = assess_execution_recovery(
        task=_recovery_task("approved"),
        events=[],
        mission_id="mission-recovery",
        workspace_id="workspace-recovery",
        now=datetime(2026, 11, 19, 12, tzinfo=timezone.utc),
        stale_after=timedelta(minutes=5),
    )
    assert result.classification == "not_started"


def test_recovery_assessment_keeps_stale_started_attempt_outcome_unknown():
    result = assess_execution_recovery(
        task=_recovery_task("executing"),
        events=[_recovery_event("task.started", "attempt-1:started")],
        assigned_engine_id="content_intelligence",
        assigned_capability="research.analyze",
        mission_id="mission-recovery",
        workspace_id="workspace-recovery",
        now=datetime(2026, 11, 19, 12, tzinfo=timezone.utc),
        stale_after=timedelta(minutes=5),
    )
    assert result.classification == "outcome_unknown"
    assert result.attempt_key == "attempt-1"
    assert "no_authoritative_terminal_outcome" in result.reason


def test_recovery_assessment_does_not_escalate_a_fresh_execution():
    result = assess_execution_recovery(
        task=_recovery_task("executing"),
        events=[_recovery_event("task.started", "attempt-1:started", created_at="2026-11-19T11:59:00+00:00")],
        assigned_engine_id="content_intelligence",
        assigned_capability="research.analyze",
        mission_id="mission-recovery",
        workspace_id="workspace-recovery",
        now=datetime(2026, 11, 19, 12, tzinfo=timezone.utc),
        stale_after=timedelta(minutes=5),
    )
    assert result.classification == "not_stale"


def test_recovery_assessment_reconciles_matching_durable_completion():
    result = assess_execution_recovery(
        task=_recovery_task("completed"),
        events=[
            _recovery_event("task.started", "attempt-1:started"),
            _recovery_event("task.completed", "attempt-1:completed", created_at="2026-11-19T10:01:00+00:00", payload={"summary": "Done", "completed_at": "2026-11-19T10:01:00+00:00"}),
        ],
        mission_id="mission-recovery",
        workspace_id="workspace-recovery",
        assigned_engine_id="content_intelligence",
        assigned_capability="research.analyze",
        now=datetime(2026, 11, 19, 12, tzinfo=timezone.utc),
        stale_after=timedelta(minutes=5),
    )
    assert result.classification == "completed_response_lost"
    assert len(result.evidence_event_ids) == 2


def test_recovery_assessment_requires_explicit_no_side_effects_evidence():
    events = [
        _recovery_event("task.started", "attempt-1:started"),
        _recovery_event(
            "task.failed", "attempt-1:failed",
            payload={"no_side_effects_confirmed": True, "no_side_effects_evidence_ref": "engine-receipt:attempt-1"},
            actor_type="system", actor_id="director_recovery_reconciler",
        ),
    ]
    result = assess_execution_recovery(
        task=_recovery_task("failed"),
        events=events,
        assigned_engine_id="content_intelligence",
        assigned_capability="research.analyze",
        mission_id="mission-recovery",
        workspace_id="workspace-recovery",
        now=datetime(2026, 11, 19, 12, tzinfo=timezone.utc),
        stale_after=timedelta(minutes=5),
    )
    assert result.classification == "failed_reconsiderable"
    assert result.failure_category is None

    events[1]["payload"] = {"reason": "timeout"}
    result = assess_execution_recovery(
        task=_recovery_task("failed"),
        events=events,
        mission_id="mission-recovery",
        workspace_id="workspace-recovery",
        now=datetime(2026, 11, 19, 12, tzinfo=timezone.utc),
        stale_after=timedelta(minutes=5),
    )
    assert result.classification == "outcome_unknown"


def test_recovery_assessment_classifies_failed_task_error():
    events = [
        _recovery_event("task.started", "attempt-1:started"),
        _recovery_event(
            "task.failed", "attempt-1:failed",
            payload={"reason": "timeout"},
            actor_type="system", actor_id="director_recovery_reconciler",
        ),
    ]
    result = assess_execution_recovery(
        task=_recovery_task("failed"),
        events=events,
        assigned_engine_id="content_intelligence",
        assigned_capability="research.analyze",
        mission_id="mission-recovery",
        workspace_id="workspace-recovery",
        now=datetime(2026, 11, 19, 12, tzinfo=timezone.utc),
        stale_after=timedelta(minutes=5),
    )
    assert result.classification == "outcome_unknown"
    assert result.failure_category == "NETWORK_TIMEOUT"


def test_recovery_assessment_fails_closed_on_scope_mismatch_or_missing_start():
    mismatched = _recovery_event("task.started", "attempt-1:started")
    mismatched["workspace_id"] = "another-workspace"
    result = assess_execution_recovery(
        task=_recovery_task("executing"),
        events=[mismatched],
        mission_id="mission-recovery",
        workspace_id="workspace-recovery",
        now=datetime(2026, 11, 19, 12, tzinfo=timezone.utc),
        stale_after=timedelta(minutes=5),
    )
    assert result.classification == "outcome_unknown"
    assert result.reason == "execution_start_event_missing_or_duplicated"


@pytest.mark.asyncio
async def test_runtime_recovery_assessment_is_read_only_and_never_dispatches():
    store = MemoryMissionStore()
    store.task["status"] = "executing"
    store.task["payload"]["status"] = "executing"
    store.row["state_snapshot"]["task_status"][store.task_id] = "executing"
    store.row["state_snapshot"]["task_assignments"][store.task_id] = {
        "engine_id": "content_intelligence", "capability": "research.analyze"
    }
    store.events.append({
        "event_id": "event-start",
        "mission_id": store.mission_id,
        "scope_type": "workspace",
        "workspace_id": store.workspace_id,
        "task_id": store.task_id,
        "event_type": "task.started",
        "actor_type": "operator",
        "actor_id": "operator-1",
        "idempotency_key": "attempt-read-only:started",
        "created_at": "2026-11-19T10:00:00+00:00",
        "correlation_id": "corr-attempt-1",
        "payload": {"requested_by": "operator-1", "attempt_id": "attempt-read-only", "engine_id": "content_intelligence", "capability": "research.analyze"},
    })
    before_task = copy.deepcopy(store.task)
    before_row = copy.deepcopy(store.row)
    before_events = copy.deepcopy(store.events)
    registry = AdapterRegistry()
    registry.register(FakeNativeAdapter("content_intelligence", "Test adapter result."))
    runtime = MissionOrchestrationRuntime(store=store, adapters=registry)

    result = await runtime.assess_task_recovery(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        stale_after_seconds=300,
        now=datetime(2026, 11, 19, 12, tzinfo=timezone.utc),
    )

    assert result.classification == "outcome_unknown"
    assert result.reason == "stale_execution_has_no_authoritative_terminal_outcome_hold_and_reconcile"
    assert store.task == before_task
    assert store.row == before_row
    assert store.events == before_events


def test_recovery_assessment_rejects_terminal_event_conflicting_with_executing_task():
    result = assess_execution_recovery(
        task=_recovery_task("executing"),
        events=[
            _recovery_event("task.started", "attempt-1:started"),
            _recovery_event(
                "task.completed", "attempt-1:completed",
                payload={"summary": "Done", "completed_at": "2026-11-19T10:01:00+00:00"},
            ),
        ],
        mission_id="mission-recovery",
        workspace_id="workspace-recovery",
        assigned_engine_id="content_intelligence",
        assigned_capability="research.analyze",
        now=datetime(2026, 11, 19, 12, tzinfo=timezone.utc),
        stale_after=timedelta(minutes=5),
    )
    assert result.classification == "outcome_unknown"
    assert result.reason == "terminal_event_conflicts_with_executing_canonical_task"


def test_recovery_assessment_rejects_approved_task_with_orphan_terminal_event():
    result = assess_execution_recovery(
        task=_recovery_task("approved"),
        events=[_recovery_event("task.failed", "orphan:failed")],
        mission_id="mission-recovery",
        workspace_id="workspace-recovery",
        now=datetime(2026, 11, 19, 12, tzinfo=timezone.utc),
        stale_after=timedelta(minutes=5),
    )
    assert result.classification == "outcome_unknown"
    assert result.reason == "approved_task_has_execution_lifecycle_event"



def test_recovery_assessment_rejects_attempt_key_payload_mismatch():
    start = _recovery_event("task.started", "attempt-1:started")
    start["payload"]["attempt_id"] = "another-attempt"
    result = assess_execution_recovery(
        task=_recovery_task("executing"),
        events=[start],
        assigned_engine_id="content_intelligence",
        assigned_capability="research.analyze",
        mission_id="mission-recovery",
        workspace_id="workspace-recovery",
        now=datetime(2026, 11, 19, 12, tzinfo=timezone.utc),
        stale_after=timedelta(minutes=5),
    )
    assert result.classification == "outcome_unknown"
    assert result.reason == "execution_attempt_identity_engine_or_capability_mismatch"


@pytest.mark.asyncio
async def test_runtime_reconciliation_without_adapter_support_stays_unknown_and_read_only():
    store = MemoryMissionStore()
    store.task["status"] = "executing"
    store.task["payload"]["status"] = "executing"
    store.row["state_snapshot"]["task_status"][store.task_id] = "executing"
    store.row["state_snapshot"]["task_assignments"][store.task_id] = {
        "engine_id": "content_intelligence", "capability": "research.analyze"
    }
    store.events.append({
        "event_id": "event-start", "mission_id": store.mission_id,
        "scope_type": "workspace", "workspace_id": store.workspace_id,
        "task_id": store.task_id, "event_type": "task.started",
        "actor_type": "operator", "actor_id": "operator-1",
        "idempotency_key": "attempt-phase-c:started",
        "correlation_id": "corr-phase-c", "created_at": "2026-11-19T10:00:00+00:00",
        "payload": {
            "attempt_id": "attempt-phase-c", "engine_id": "content_intelligence",
            "capability": "research.analyze", "requested_by": "operator-1",
        },
    })
    adapter = FakeNativeAdapter("content_intelligence", "Should never be invoked during reconciliation.")
    registry = AdapterRegistry()
    registry.register(adapter)
    runtime = MissionOrchestrationRuntime(store=store, adapters=registry)
    before_task = copy.deepcopy(store.task)
    before_row = copy.deepcopy(store.row)
    before_events = copy.deepcopy(store.events)

    result = await runtime.reconcile_task_attempt(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
    )

    assert result.status == "unknown"
    assert result.authoritative is False
    assert adapter.calls == []
    assert store.task == before_task
    assert store.row == before_row
    assert store.events == before_events


@pytest.mark.asyncio
async def test_blocked_attempt_reconciliation_is_journaled_without_reopening_task():
    store = MemoryMissionStore()
    store.task["status"] = "blocked"
    store.task["payload"]["status"] = "blocked"
    store.row["state_snapshot"]["task_status"][store.task_id] = "blocked"
    store.row["state_snapshot"]["task_assignments"][store.task_id] = {
        "engine_id": "content_intelligence", "capability": "research.analyze"
    }
    store.events.append({
        "event_id": "blocked-attempt-start",
        "mission_id": store.mission_id,
        "scope_type": "workspace",
        "workspace_id": store.workspace_id,
        "task_id": store.task_id,
        "event_type": "task.started",
        "actor_type": "operator",
        "actor_id": "operator-1",
        "idempotency_key": "blocked-attempt-001:started",
        "correlation_id": "blocked-attempt-correlation",
        "created_at": "2026-11-19T10:00:00+00:00",
        "payload": {
            "attempt_id": "blocked-attempt-001",
            "engine_id": "content_intelligence",
            "capability": "research.analyze",
        },
    })
    adapter = FakeNativeAdapter("content_intelligence", "Must not be invoked by reconciliation.")
    registry = AdapterRegistry()
    registry.register(adapter)
    runtime = MissionOrchestrationRuntime(store=store, adapters=registry)

    result = await runtime.reconcile_and_record_task_attempt(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        correlation_id="blocked-reconcile-correlation",
    )

    assert result.status == "unknown"
    assert result.authoritative is False
    assert adapter.calls == []
    assert store.task["status"] == "blocked"
    assert store.row["state_snapshot"]["task_status"][store.task_id] == "blocked"
    event = store.events[-1]
    assert event["event_type"] == "task.reconciliation.observed"
    assert event["actor_type"] == "system"
    assert event["actor_id"] == "director_recovery_reconciler"
    assert event["payload"]["attempt_id"] == "blocked-attempt-001"
    assert event["payload"]["status"] == "unknown"


@pytest.mark.asyncio
async def test_operator_recovery_review_is_audited_and_does_not_change_task_authority():
    store = MemoryMissionStore()
    store.task["status"] = "executing"
    store.task["payload"]["status"] = "executing"
    store.row["state_snapshot"]["task_status"][store.task_id] = "executing"
    store.row["state_snapshot"]["task_assignments"][store.task_id] = {
        "engine_id": "content_intelligence", "capability": "research.analyze"
    }
    store.events.append({
        "event_id": "recovery-review-start",
        "mission_id": store.mission_id,
        "scope_type": "workspace",
        "workspace_id": store.workspace_id,
        "task_id": store.task_id,
        "event_type": "task.started",
        "actor_type": "operator",
        "actor_id": "operator-1",
        "idempotency_key": "recovery-review-attempt:started",
        "correlation_id": "recovery-review-corr-001",
        "created_at": "2026-11-19T10:00:00+00:00",
        "payload": {
            "attempt_id": "recovery-review-attempt",
            "engine_id": "content_intelligence",
            "capability": "research.analyze",
        },
    })
    registry = AdapterRegistry()
    registry.register(FakeNativeAdapter("content_intelligence", "Test adapter result."))
    runtime = MissionOrchestrationRuntime(store=store, adapters=registry)
    before_task = copy.deepcopy(store.task)
    snapshot = await runtime.review_task_recovery(
        mission_id=store.mission_id, workspace_id=store.workspace_id, task_id=store.task_id,
        operator_id="operator-1", decision="hold",
        reason="The engine outcome cannot yet be proven.",
        idempotency_key="recovery-review-hold-001", correlation_id="recovery-review-corr-001",
    )
    assert snapshot.state_snapshot["task_status"][store.task_id] == "executing"
    assert store.task == before_task
    event = store.events[-1]
    assert event["event_type"] == "task.recovery.reviewed"
    assert event["actor_type"] == "operator" and event["actor_id"] == "operator-1"
    assert event["payload"]["decision"] == "hold"


@pytest.mark.asyncio
async def test_native_engine_invocation_exception_preserves_uncertain_attempt_without_failure_event():
    class RaisingAdapter(FakeNativeAdapter):
        async def invoke(self, context):
            self.calls.append(context)
            raise RuntimeError("simulated_transport_disconnect_after_dispatch")

    store = MemoryMissionStore()
    registry = AdapterRegistry()
    adapter = RaisingAdapter("content_intelligence", "This adapter must not return.")
    registry.register(adapter)
    runtime = MissionOrchestrationRuntime(
        store=store,
        adapters=registry,
        task_state_callback=lambda *args: None,
        default_timeout_seconds=1.0,
    )
    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        capability="research.analyze",
        idempotency_key="assign-exception",
        correlation_id="corr-exception",
    )
    approved_at = datetime(2026, 11, 19, 12, 20, tzinfo=timezone.utc)
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-exception",
        approved_at=approved_at,
        idempotency_key=f"director-task-approval:{store.task_id}:{approved_at.isoformat()}",
        correlation_id="corr-exception",
    )

    with pytest.raises(RuntimeError, match="simulated_transport_disconnect_after_dispatch"):
        await runtime.execute_approved_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            engine_id="content_intelligence",
            objective="Exercise a non-timeout adapter failure.",
            inputs={},
            operator_id="operator-exception",
            idempotency_prefix="execute-exception",
            correlation_id="corr-exception",
            timeout_seconds=1.0,
        )

    assert len(adapter.calls) == 1
    assert store.task["status"] == "executing"
    assert store.row["state_snapshot"]["task_status"][store.task_id] == "executing"
    assert not any(event["event_type"] == "task.failed" for event in store.events)
    assert not any(event["event_type"] == "task.completed" for event in store.events)
    with pytest.raises(MissionTaskNotReady, match="canonical_director_approval_not_persisted"):
        await runtime.execute_approved_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            engine_id="content_intelligence",
            objective="A disconnected attempt must not be blindly re-dispatched.",
            inputs={},
            operator_id="operator-exception",
            idempotency_prefix="execute-exception-retry",
            correlation_id="corr-exception",
            timeout_seconds=1.0,
        )
    assert len(adapter.calls) == 1


@pytest.mark.asyncio
async def test_runtime_persists_director_spawned_agent_and_rejects_unregistered_capability():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    registry.register(FakeNativeAdapter("content_intelligence", "Read-only research result."))
    runtime = MissionOrchestrationRuntime(store=store, adapters=registry)

    with pytest.raises(MissionTransitionRejected, match="engine_capability_not_registered"):
        await runtime.spawn_agent(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            agent_id="agent-invalid",
            engine_id="content_intelligence",
            capability="external.publish",
            role="Publisher",
            idempotency_key="spawn-invalid",
            correlation_id="corr-swarm-runtime",
        )

    snapshot = await runtime.spawn_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        agent_id="agent-research-1",
        engine_id="content_intelligence",
        capability="research.analyze",
        role="Independent researcher",
        idempotency_key="spawn-research-1",
        correlation_id="corr-swarm-runtime",
    )
    assert snapshot.state_snapshot["agents"]["agent-research-1"]["status"] == "spawned"
    assert store.events[-1]["event_type"] == "agent.spawned"

    snapshot = await runtime.update_agent_status(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_id="agent-research-1",
        status="running",
        idempotency_key="agent-research-1-running",
        correlation_id="corr-swarm-runtime",
    )
    assert snapshot.state_snapshot["agents"]["agent-research-1"]["status"] == "running"

    snapshot = await runtime.update_agent_status(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_id="agent-research-1",
        status="completed",
        idempotency_key="agent-research-1-completed",
        correlation_id="corr-swarm-runtime",
    )
    assert snapshot.state_snapshot["agents"]["agent-research-1"]["status"] == "completed"
    assert [event["event_type"] for event in store.events] == [
        "agent.spawned", "agent.status.changed", "agent.status.changed"
    ]


@pytest.mark.asyncio
async def test_runtime_plans_and_adds_dynamic_swarm_waves_with_remaining_capacity():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    registry.register(FakeNativeAdapter("content_intelligence", "Research contribution."))
    registry.register(FakeNativeAdapter("meta_engine", "Independent review.", capability="review.analyze"))
    runtime = MissionOrchestrationRuntime(store=store, adapters=registry)

    first_plan, first_snapshot = await runtime.spawn_swarm(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_ids=[store.task_id],
        complexity_score=0.2,
        candidates=[
            SwarmCandidate(
                agent_id="agent-research",
                task_id=store.task_id,
                engine_id="content_intelligence",
                capability="research.analyze",
                role="Research specialist",
            ),
        ],
        idempotency_prefix="swarm-wave-1",
        correlation_id="corr-dynamic-swarm",
        limits=SwarmLimits(max_agents=4, max_parallel_agents=4),
    )
    assert [item.agent_id for item in first_plan.selected] == ["agent-research"]
    assert first_snapshot.state_snapshot["agents"]["agent-research"]["status"] == "spawned"

    second_plan, second_snapshot = await runtime.spawn_swarm(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_ids=[store.task_id],
        complexity_score=0.5,
        candidates=[
            SwarmCandidate(
                agent_id="agent-review",
                task_id=store.task_id,
                engine_id="meta_engine",
                capability="review.analyze",
                role="Independent reviewer",
            ),
        ],
        idempotency_prefix="swarm-wave-2",
        correlation_id="corr-dynamic-swarm",
        limits=SwarmLimits(max_agents=4, max_parallel_agents=4),
    )
    assert [item.agent_id for item in second_plan.selected] == ["agent-review"]
    assert set(second_snapshot.state_snapshot["agents"]) == {"agent-research", "agent-review"}
    assert [event["event_type"] for event in store.events] == ["agent.spawned", "agent.spawned"]

@pytest.mark.asyncio
async def test_registered_swarm_agent_invokes_native_adapter_and_persists_advisory_contribution():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    researcher = FakeNativeAdapter(
        "content_intelligence",
        "Three evidence-backed findings were collected.",
    )
    registry.register(researcher)
    runtime = MissionOrchestrationRuntime(store=store, adapters=registry)

    await runtime.spawn_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        agent_id="swarm-researcher-1",
        engine_id="content_intelligence",
        capability="research.analyze",
        role="Evidence researcher",
        estimated_tokens=500,
        idempotency_key="swarm-agent-spawn-1",
        correlation_id="corr-swarm-agent-1",
    )

    contribution = await runtime.execute_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_id="swarm-researcher-1",
        objective="Research the admitted mission topic.",
        inputs={"topic": "Malawi SME digital adoption"},
        idempotency_prefix="swarm-agent-run-1",
        correlation_id="corr-swarm-agent-1",
    )

    agent = store.row["state_snapshot"]["agents"]["swarm-researcher-1"]
    assert len(researcher.calls) == 1
    assert researcher.calls[0].workspace_id == store.workspace_id
    assert researcher.calls[0].task_id == store.task_id
    assert contribution.authority == "none"
    assert agent["status"] == "completed"
    assert agent["contribution"]["status"] == "completed"
    assert agent["contribution"]["summary"] == contribution.summary
    assert agent["contribution"]["evidence"][0]["ref"] == "source:content_intelligence"
    assert agent["contribution"]["usage_tokens"] == 125
    assert agent["contribution"]["authority"] == "none"
    assert agent["contribution"]["side_effect_class"] == "advisory_only"
    assert store.row["state_snapshot"]["budget"]["tokens_used"] == 125
    assert store.task["status"] == "approval_required"
    assert [event["event_type"] for event in store.events] == [
        "agent.spawned",
        "agent.status.changed",
        "agent.contribution.recorded",
        "agent.status.changed",
    ]


@pytest.mark.asyncio
async def test_registered_swarm_agent_replays_persisted_contribution_without_dispatch():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    researcher = FakeNativeAdapter(
        "content_intelligence",
        "Three evidence-backed findings were collected.",
    )
    registry.register(researcher)
    runtime = MissionOrchestrationRuntime(store=store, adapters=registry)
    await runtime.spawn_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        agent_id="swarm-researcher-replay",
        engine_id="content_intelligence",
        capability="research.analyze",
        role="Evidence researcher",
        estimated_tokens=500,
        idempotency_key="swarm-agent-spawn-replay",
        correlation_id="corr-swarm-replay",
    )

    first = await runtime.execute_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_id="swarm-researcher-replay",
        objective="Research the admitted mission topic.",
        inputs={"topic": "Malawi SME digital adoption"},
        idempotency_prefix="swarm-agent-run-replay",
        correlation_id="corr-swarm-replay",
    )
    assert len(researcher.calls) == 1

    replayed = await runtime.execute_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_id="swarm-researcher-replay",
        objective="Research the admitted mission topic.",
        inputs={"topic": "Malawi SME digital adoption"},
        idempotency_prefix="swarm-agent-run-replay",
        correlation_id="corr-swarm-replay",
    )
    assert len(researcher.calls) == 1
    assert replayed.source_metadata["replayed"] is True
    assert replayed.summary == first.summary
    assert replayed.evidence[0]["ref"] == "source:content_intelligence"
    assert store.row["state_snapshot"]["agents"]["swarm-researcher-replay"]["status"] == "completed"

    # Simulate a crash after the contribution committed but before the agent
    # reached its completed state. Replay must repair the lifecycle without
    # invoking the adapter again.
    store.events.pop()
    store.idempotency.pop("swarm-agent-run-replay:completed", None)
    store.row["version"] -= 1
    store.row["state_snapshot"]["agents"]["swarm-researcher-replay"]["status"] = "running"
    repaired = await runtime.execute_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_id="swarm-researcher-replay",
        objective="Research the admitted mission topic.",
        inputs={"topic": "Malawi SME digital adoption"},
        idempotency_prefix="swarm-agent-run-replay",
        correlation_id="corr-swarm-replay",
    )
    assert repaired.source_metadata["replayed"] is True
    assert store.row["state_snapshot"]["agents"]["swarm-researcher-replay"]["status"] == "completed"
    assert len(researcher.calls) == 1

    with pytest.raises(MissionRuntimeConflict, match="agent_execution_replay_conflict"):
        await runtime.execute_agent(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            agent_id="swarm-researcher-replay",
            objective="A different objective under the same attempt identity.",
            inputs={"topic": "Malawi SME digital adoption"},
            idempotency_prefix="swarm-agent-run-replay",
            correlation_id="corr-swarm-replay",
        )
    assert len(researcher.calls) == 1


@pytest.mark.asyncio
async def test_agent_execution_claim_replay_is_refused_before_second_dispatch():
    """Two instances racing on one attempt must dispatch the adapter once.

    The durable ``{prefix}:running`` event is the claim boundary. A second
    writer that still holds the pre-claim projection gets a replay from the
    journal; that replay must stop the attempt before the adapter runs.
    """
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    researcher = FakeNativeAdapter(
        "content_intelligence",
        "Three evidence-backed findings were collected.",
    )
    registry.register(researcher)
    runtime = MissionOrchestrationRuntime(store=store, adapters=registry)
    await runtime.spawn_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        agent_id="swarm-researcher-claim-race",
        engine_id="content_intelligence",
        capability="research.analyze",
        role="Evidence researcher",
        estimated_tokens=500,
        idempotency_key="swarm-agent-spawn-claim-race",
        correlation_id="corr-claim-race",
    )

    # This process read the mission before the other writer claimed the agent.
    stale_row = copy.deepcopy(store.row)
    await runtime.update_agent_status(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_id="swarm-researcher-claim-race",
        status="running",
        idempotency_key="swarm-agent-run-claim-race:running",
        correlation_id="corr-claim-race",
    )
    store.row = stale_row
    events_before = len(store.events)

    with pytest.raises(
        MissionRuntimeConflict, match="agent_execution_claim_already_committed"
    ):
        await runtime.execute_agent(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            agent_id="swarm-researcher-claim-race",
            objective="Research the admitted mission topic.",
            inputs={"topic": "Malawi SME digital adoption"},
            idempotency_prefix="swarm-agent-run-claim-race",
            correlation_id="corr-claim-race",
        )

    assert researcher.calls == []
    assert len(store.events) == events_before
    assert [event["event_type"] for event in store.events] == [
        "agent.spawned",
        "agent.status.changed",
    ]


@pytest.mark.asyncio
async def test_agent_status_replay_without_claim_stays_idempotent():
    """Only the execution claim is refusal-guarded; lifecycle replay is unchanged."""
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    registry.register(FakeNativeAdapter("content_intelligence", "Findings."))
    runtime = MissionOrchestrationRuntime(store=store, adapters=registry)
    await runtime.spawn_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        agent_id="swarm-researcher-lifecycle-replay",
        engine_id="content_intelligence",
        capability="research.analyze",
        role="Evidence researcher",
        estimated_tokens=500,
        idempotency_key="swarm-agent-spawn-lifecycle-replay",
        correlation_id="corr-lifecycle-replay",
    )

    stale_row = copy.deepcopy(store.row)
    first = await runtime.update_agent_status(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_id="swarm-researcher-lifecycle-replay",
        status="running",
        idempotency_key="swarm-agent-run-lifecycle-replay:running",
        correlation_id="corr-lifecycle-replay",
    )
    store.row = stale_row
    replayed = await runtime.update_agent_status(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_id="swarm-researcher-lifecycle-replay",
        status="running",
        idempotency_key="swarm-agent-run-lifecycle-replay:running",
        correlation_id="corr-lifecycle-replay",
    )

    assert replayed.version == store.row["version"]
    assert first.version == store.row["version"] + 1
    assert [event["event_type"] for event in store.events] == [
        "agent.spawned",
        "agent.status.changed",
    ]


@pytest.mark.asyncio
async def test_registered_swarm_agent_holds_dispatch_until_dependencies_complete():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    researcher = FakeNativeAdapter(
        "content_intelligence",
        "Three evidence-backed findings were collected.",
    )
    registry.register(researcher)
    runtime = MissionOrchestrationRuntime(store=store, adapters=registry)
    await runtime.spawn_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        agent_id="swarm-researcher-dependent",
        engine_id="content_intelligence",
        capability="research.analyze",
        role="Evidence researcher",
        estimated_tokens=500,
        idempotency_key="swarm-agent-spawn-dependent",
        correlation_id="corr-swarm-dependent",
    )
    store.task["payload"]["depends_on"] = ["task-prerequisite"]
    store.extra_tasks["task-prerequisite"] = {
        "id": "task-prerequisite",
        "scope_type": "workspace",
        "workspace_id": store.workspace_id,
        "status": "executing",
        "payload": {"id": "task-prerequisite"},
    }

    with pytest.raises(MissionTaskNotReady, match="mission_dependency_not_completed"):
        await runtime.execute_agent(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            agent_id="swarm-researcher-dependent",
            objective="Research the admitted mission topic.",
            inputs={"topic": "Malawi SME digital adoption"},
            idempotency_prefix="swarm-agent-run-dependent",
            correlation_id="corr-swarm-dependent",
        )
    assert len(researcher.calls) == 0
    assert store.row["state_snapshot"]["agents"]["swarm-researcher-dependent"]["status"] == "spawned"

    store.extra_tasks["task-prerequisite"]["status"] = "completed"
    contribution = await runtime.execute_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_id="swarm-researcher-dependent",
        objective="Research the admitted mission topic.",
        inputs={"topic": "Malawi SME digital adoption"},
        idempotency_prefix="swarm-agent-run-dependent",
        correlation_id="corr-swarm-dependent",
    )
    assert len(researcher.calls) == 1
    assert contribution.status == "completed"

    store.extra_tasks["task-prerequisite"]["status"] = "executing"
    replayed = await runtime.execute_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_id="swarm-researcher-dependent",
        objective="Research the admitted mission topic.",
        inputs={"topic": "Malawi SME digital adoption"},
        idempotency_prefix="swarm-agent-run-dependent",
        correlation_id="corr-swarm-dependent",
    )
    assert replayed.source_metadata["replayed"] is True
    assert len(researcher.calls) == 1


@pytest.mark.asyncio
async def test_registered_swarm_agent_fails_closed_on_missing_or_malformed_dependencies():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    researcher = FakeNativeAdapter("content_intelligence", "Research contribution.")
    registry.register(researcher)
    runtime = MissionOrchestrationRuntime(store=store, adapters=registry)
    await runtime.spawn_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        agent_id="swarm-researcher-invalid-deps",
        engine_id="content_intelligence",
        capability="research.analyze",
        role="Evidence researcher",
        estimated_tokens=500,
        idempotency_key="swarm-agent-spawn-invalid-deps",
        correlation_id="corr-swarm-invalid-deps",
    )

    store.task["payload"]["depends_on"] = ["task-missing"]
    with pytest.raises(MissionTaskNotReady, match="mission_dependency_missing_or_out_of_scope"):
        await runtime.execute_agent(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            agent_id="swarm-researcher-invalid-deps",
            objective="Research the admitted mission topic.",
            inputs={},
            idempotency_prefix="swarm-agent-run-invalid-deps",
            correlation_id="corr-swarm-invalid-deps",
        )

    store.task["payload"]["depends_on"] = "task-not-a-list"
    with pytest.raises(MissionTaskNotReady, match="mission_task_dependencies_invalid"):
        await runtime.execute_agent(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            agent_id="swarm-researcher-invalid-deps",
            objective="Research the admitted mission topic.",
            inputs={},
            idempotency_prefix="swarm-agent-run-invalid-deps",
            correlation_id="corr-swarm-invalid-deps",
        )

    store.task["payload"]["depends_on"] = [f"task-dependency-{index}" for index in range(51)]
    with pytest.raises(MissionTaskNotReady, match="mission_task_dependencies_limit_exceeded"):
        await runtime.execute_agent(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            agent_id="swarm-researcher-invalid-deps",
            objective="Research the admitted mission topic.",
            inputs={},
            idempotency_prefix="swarm-agent-run-invalid-deps",
            correlation_id="corr-swarm-invalid-deps",
        )

    store.task["payload"]["depends_on"] = [store.task_id]
    with pytest.raises(MissionTaskNotReady, match="mission_task_dependency_self_reference"):
        await runtime.execute_agent(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            agent_id="swarm-researcher-invalid-deps",
            objective="Research the admitted mission topic.",
            inputs={},
            idempotency_prefix="swarm-agent-run-invalid-deps",
            correlation_id="corr-swarm-invalid-deps",
        )
    assert len(researcher.calls) == 0


class PlatformAdvisoryMissionStore:
    def __init__(self, *, agent_status="completed"):
        self.row = {
            "mission_id": "platform-recovery-mission",
            "scope_type": "platform",
            "workspace_id": None,
            "version": 0,
            "status": "running",
            "phase": "collaboration",
            "task_ids": ["recovery-task"],
            "state_snapshot": {
                "task_ids": ["recovery-task"],
                "task_status": {"recovery-task": "approval_required"},
                "task_assignments": {},
                "engine_progress": {},
                "task_results": {},
                "task_reconciliations": {},
                "evidence_refs": [],
                "unresolved_disagreements": [],
                "pending_handoffs": {},
                "pending_questions": {},
                "agents": {
                    "diagnostician": {
                        "agent_id": "diagnostician",
                        "task_id": "recovery-task",
                        "status": agent_status,
                    }
                },
                "active_reasoning_round": 0,
                "budget": {
                    "max_rounds": 3,
                    "rounds_used": 0,
                    "tokens_used": 0,
                    "provider_calls": 0,
                    "max_tokens": None,
                    "max_provider_calls": None,
                    "exhausted": False,
                },
            },
        }
        self.events = []

    async def get_mission(self, *, mission_id, scope_type, workspace_id=None):
        if mission_id != self.row["mission_id"] or scope_type != "platform" or workspace_id is not None:
            return None
        return copy.deepcopy(self.row)

    async def append_event(self, event):
        if event.expected_version != self.row["version"]:
            return {"error": "director_mission_version_conflict"}
        self.row.update({
            "version": self.row["version"] + 1,
            "status": event.status,
            "phase": event.phase,
            "state_snapshot": copy.deepcopy(dict(event.state_snapshot)),
        })
        self.events.append(event)
        return {"version": self.row["version"], "replayed": False}


@pytest.mark.asyncio
async def test_advisory_recovery_finalizes_partial_and_keeps_tasks_approval_required():
    store = PlatformAdvisoryMissionStore()
    runtime = MissionOrchestrationRuntime(store=store, adapters=object())

    result = await runtime.finalize_advisory_mission(
        mission_id=store.row["mission_id"],
        workspace_id=None,
        idempotency_key="advisory-finalized-once",
        correlation_id="recovery-correlation",
    )

    assert result.status == "partial"
    assert result.phase == "review"
    assert result.state_snapshot["task_status"]["recovery-task"] == "approval_required"
    assert store.events[0].event_type == "mission.partial"
    assert "separate governed human review" in store.events[0].payload["reason"]


@pytest.mark.asyncio
async def test_advisory_recovery_does_not_finalize_while_specialist_is_active():
    store = PlatformAdvisoryMissionStore(agent_status="running")
    runtime = MissionOrchestrationRuntime(store=store, adapters=object())

    with pytest.raises(MissionTransitionRejected, match="advisory_mission_has_active_agents"):
        await runtime.finalize_advisory_mission(
            mission_id=store.row["mission_id"],
            workspace_id=None,
            idempotency_key="advisory-finalized-once",
            correlation_id="recovery-correlation",
        )

    assert store.row["status"] == "running"
    assert store.events == []



@pytest.mark.asyncio
async def test_workspace_advisory_mission_finalizes_partial_without_approving_tasks():
    store = MemoryMissionStore()
    store.row["status"] = "running"
    store.row["phase"] = "collaboration"
    store.row["state_snapshot"]["agents"] = {
        "kb-agent": {"agent_id": "kb-agent", "task_id": store.task_id, "status": "completed"},
        "draft-agent": {"agent_id": "draft-agent", "task_id": store.task_id, "status": "completed"},
    }
    # Scheduled auto-admitted proposals preserve their planned, unapproved task state.
    store.row["state_snapshot"]["task_status"][store.task_id] = "planned"
    store.task["status"] = "planned"
    runtime = MissionOrchestrationRuntime(store=store, adapters=object())
    result = await runtime.finalize_advisory_mission(
        mission_id=store.mission_id, workspace_id=store.workspace_id,
        idempotency_key="workspace-advisory-finalized-once",
        correlation_id="workspace-advisory-correlation",
    )
    assert result.status == "partial"
    assert result.phase == "review"
    assert result.state_snapshot["task_status"][store.task_id] == "planned"
    assert store.task["status"] == "planned"
    assert [event["event_type"] for event in store.events] == ["mission.partial"]
    assert "separate governed human review" in store.events[0]["payload"]["reason"]
@pytest.mark.asyncio
async def test_runtime_audited_worker_wave_reconciliation_binds_scope_version_and_operator():
    store = MemoryMissionStore()
    calls = []

    async def reconcile_worker_wave_audited(**kwargs):
        calls.append(kwargs)
        return {
            "wave_id": kwargs["wave_id"],
            "status": "needs_reconciliation",
            "recovery": "outcome_unknown",
            "mission_version": kwargs["expected_version"] + 1,
            "replayed": False,
            "automatic_retry_permitted": False,
        }

    store.reconcile_worker_wave_audited = reconcile_worker_wave_audited
    runtime = MissionOrchestrationRuntime(store=store, adapters=AdapterRegistry())

    result = await runtime.reconcile_worker_wave(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        wave_id="wave-uncertain",
        operator_id="operator-1",
        reason="A provider acknowledgement was lost; hold for evidence review.",
        idempotency_key="request-123456",
        correlation_id="correlation-123",
    )

    assert result["recovery"] == "outcome_unknown"
    assert result["automatic_retry_permitted"] is False
    assert len(calls) == 1
    call = calls[0]
    assert call["workspace_id"] == store.workspace_id
    assert call["mission_id"] == store.mission_id
    assert call["wave_id"] == "wave-uncertain"
    assert call["expected_version"] == 0
    assert call["actor_id"] == "operator-1"
    assert call["reason"].startswith("A provider acknowledgement")
    assert call["idempotency_key"] == "worker-wave-reconciliation:request-123456"
    assert len(call["request_fingerprint"]) == 64
    assert call["correlation_id"] == "correlation-123"


@pytest.mark.asyncio
async def test_runtime_audited_worker_wave_reconciliation_fails_closed_on_foreign_scope():
    store = MemoryMissionStore()
    calls = []

    async def reconcile_worker_wave_audited(**kwargs):
        calls.append(kwargs)
        return {}

    store.reconcile_worker_wave_audited = reconcile_worker_wave_audited
    runtime = MissionOrchestrationRuntime(store=store, adapters=AdapterRegistry())

    with pytest.raises(MissionRuntimeNotFound):
        await runtime.reconcile_worker_wave(
            mission_id=store.mission_id,
            workspace_id="foreign-workspace",
            wave_id="wave-uncertain",
            operator_id="operator-1",
            reason="Review",
            idempotency_key="request-123456",
            correlation_id="correlation-123",
        )
    assert calls == []


@pytest.mark.asyncio
async def test_runtime_audited_worker_wave_reconciliation_validates_operator_request():
    store = MemoryMissionStore()
    calls = []

    async def reconcile_worker_wave_audited(**kwargs):
        calls.append(kwargs)
        return {}

    store.reconcile_worker_wave_audited = reconcile_worker_wave_audited
    runtime = MissionOrchestrationRuntime(store=store, adapters=AdapterRegistry())

    with pytest.raises(ValueError, match="worker_wave_reason_required"):
        await runtime.reconcile_worker_wave(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            wave_id="wave-uncertain",
            operator_id="operator-1",
            reason=" ",
            idempotency_key="request-123456",
            correlation_id="correlation-123",
        )
    assert calls == []


@pytest.mark.asyncio
async def test_mission_completion_rejects_snapshot_change_after_health_assessment(monkeypatch):
    store = MemoryMissionStore()
    runtime = MissionOrchestrationRuntime(store=store, adapters=AdapterRegistry())
    assessed = SimpleNamespace(classification="HEALTHY", mission_version=4)
    newer_snapshot = SimpleNamespace(version=5)
    commits = []

    async def assess_health(**kwargs):
        return assessed

    async def load_snapshot(**kwargs):
        return newer_snapshot

    async def commit(*args, **kwargs):
        commits.append(kwargs)
        return newer_snapshot

    monkeypatch.setattr(runtime, "assess_mission_health", assess_health)
    monkeypatch.setattr(runtime, "load_snapshot", load_snapshot)

    monkeypatch.setattr(runtime, "_commit", commit)

    with pytest.raises(MissionRuntimeConflict, match="mission_changed_during_health_assessment"):
        await runtime.complete_mission(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            idempotency_key="mission-complete-race",
            correlation_id="corr-completion-race",
        )
    assert commits == []


@pytest.mark.asyncio
async def test_runtime_records_challenge_and_structured_disagreement_provenance():
    store = MemoryMissionStore()
    reviewer = FakeNativeAdapter(
        "meta_engine", "Independent review supports the finding.", capability="review.analyze"
    )
    runtime, _ = await _prepare_pending_engine_question(store, reviewer)

    challenge_snapshot = await runtime.raise_challenge(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        actor_engine_id="content_intelligence",
        challenge_id="challenge-runtime-1",
        claim_id="claim-runtime-1",
        challenge="The cited source is stale.",
        evidence_refs=["evidence-challenge-1"],
        idempotency_key="challenge-runtime-event-1",
        correlation_id="corr-runtime-collaboration",
        round_number=1,
    )
    challenge = challenge_snapshot.state_snapshot["collaboration_challenges"][-1]
    assert challenge["challenge_id"] == "challenge-runtime-1"
    assert challenge["challenger_engine"] == "content_intelligence"
    assert challenge["evidence_refs"] == ["evidence-challenge-1"]
    assert challenge["provenance"] == "engine_attested"
    assert challenge["authority"] == "none"

    disagreement_snapshot = await runtime.detect_disagreement(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        disagreement_id="disagreement-runtime-1",
        summary="The engines disagree on source quality.",
        claim_ids=["claim-runtime-1"],
        positions={
            "content_intelligence": {
                "position": "The source is current.",
                "evidence_refs": ["evidence-a"],
            },
            "meta_engine": {
                "position": "The source is stale.",
                "evidence_refs": ["evidence-b"],
            },
        },
        evidence_refs=[],
        actor_id="",
        detected_by_engine_id="content_intelligence",
        task_id=store.task_id,
        idempotency_key="disagreement-runtime-event-1",
        correlation_id="corr-runtime-collaboration",
        round_number=1,
    )
    disagreement = disagreement_snapshot.state_snapshot["collaboration_disagreements"][-1]
    assert disagreement["disagreement_id"] == "disagreement-runtime-1"
    assert disagreement["positions"]["meta_engine"]["position"] == "The source is stale."
    assert disagreement["provenance"] == "structured"
    assert disagreement["attestation_provenance"] == "engine_attested"
    assert disagreement_snapshot.state_snapshot["unresolved_disagreements"] == [
        "disagreement-runtime-1"
    ]

    resolved = await runtime.resolve_disagreement(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        disagreement_id="disagreement-runtime-1",
        resolution="The newer evidence wins.",
        actor_id="operator-1",
        actor_type="operator",
        idempotency_key="disagreement-runtime-resolve-1",
        correlation_id="corr-runtime-collaboration",
    )
    assert resolved.state_snapshot["unresolved_disagreements"] == []
    resolution = resolved.state_snapshot["resolved_disagreements"][-1]
    assert resolution["resolved_by"] == "operator-1"
    assert resolution["resolution_provenance"] == "operator_or_director_attested"


@pytest.mark.asyncio
async def test_runtime_rejects_challenge_from_unassigned_engine():
    store = MemoryMissionStore()
    reviewer = FakeNativeAdapter(
        "meta_engine", "Independent review supports the finding.", capability="review.analyze"
    )
    runtime, _ = await _prepare_pending_engine_question(store, reviewer)

    with pytest.raises(MissionTransitionRejected, match="challenge_engine_assignment_mismatch"):
        await runtime.raise_challenge(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            actor_engine_id="meta_engine",
            challenge_id="challenge-runtime-2",
            claim_id="claim-runtime-2",
            challenge="Wrong engine challenge.",
            evidence_refs=["evidence-challenge-2"],
            idempotency_key="challenge-runtime-event-2",
            correlation_id="corr-runtime-collaboration",
        )


@pytest.mark.asyncio
async def test_runtime_requires_evidence_for_structured_disagreement():
    store = MemoryMissionStore()
    reviewer = FakeNativeAdapter(
        "meta_engine", "Independent review supports the finding.", capability="review.analyze"
    )
    runtime, _ = await _prepare_pending_engine_question(store, reviewer)

    with pytest.raises(MissionTransitionRejected, match="disagreement_position_evidence_required"):
        await runtime.detect_disagreement(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            disagreement_id="disagreement-runtime-2",
            summary="Evidence-free disagreement.",
            claim_ids=["claim-runtime-2"],
            positions={
                "content_intelligence": {
                    "position": "A",
                    "evidence_refs": [],
                },
                "meta_engine": {
                    "position": "B",
                    "evidence_refs": [],
                },
            },
            evidence_refs=[],
            actor_id="operator-1",
            task_id=store.task_id,
            idempotency_key="disagreement-runtime-event-2",
            correlation_id="corr-runtime-collaboration",
        )


class FailingNativeAdapter(FakeNativeAdapter):
    """Adapter whose dispatch outcome is uncertain, leaving the task executing."""

    async def invoke(self, context):
        self.calls.append(context)
        raise RuntimeError("simulated_uncertain_dispatch")


async def _prepare_executing_task(store, *, capability="research.analyze"):
    registry = AdapterRegistry()
    owner = FailingNativeAdapter("content_intelligence", "unused", capability=capability)
    registry.register(owner)
    runtime = MissionOrchestrationRuntime(
        store=store,
        adapters=registry,
        task_state_callback=lambda *args: None,
    )
    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        capability=capability,
        idempotency_key="handoff-assign-test",
        correlation_id="corr-handoff-test",
    )
    approved_at = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-1",
        approved_at=approved_at,
        idempotency_key=f"director-task-approval:{store.task_id}:{approved_at.isoformat()}",
        correlation_id="corr-handoff-test",
    )
    with pytest.raises(RuntimeError, match="simulated_uncertain_dispatch"):
        await runtime.execute_approved_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            engine_id="content_intelligence",
            objective="Research the approved task.",
            inputs={"topic": "workspace growth"},
            operator_id="operator-1",
            idempotency_prefix="handoff-execute-test",
            correlation_id="corr-handoff-test",
        )
    assert store.task["status"] == "executing"
    return runtime, registry, owner


@pytest.mark.asyncio
async def test_handoff_transfers_ownership_only_after_recipient_acceptance():
    store = MemoryMissionStore()
    runtime, registry, owner = await _prepare_executing_task(store)
    recipient = FakeNativeAdapter("meta_engine", "Recipient result", capability="research.analyze")
    registry.register(recipient)

    requested = await runtime.request_handoff(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-1",
        actor_engine_id="content_intelligence",
        to_engine_id="meta_engine",
        reason="Specialist review required",
        idempotency_key="handoff-request-1",
        correlation_id="corr-handoff-test",
    )
    assert requested.state_snapshot["pending_handoffs"][store.task_id] == "meta_engine"
    assert requested.state_snapshot["task_assignments"][store.task_id]["engine_id"] == "content_intelligence"
    assert requested.state_snapshot["task_status"][store.task_id] == "executing"
    assert store.task["status"] == "executing"
    assert owner.calls and recipient.calls == []
    requested_event = next(
        event for event in store.events if event["event_type"] == "task.handoff.requested"
    )
    assert requested_event["actor_type"] == "operator"
    assert requested_event["actor_id"] == "operator-1"
    assert requested_event["payload"]["from_engine"] == "content_intelligence"
    assert requested_event["recipient_id"] == "meta_engine"

    accepted = await runtime.accept_handoff(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-1",
        actor_engine_id="meta_engine",
        idempotency_key="handoff-accept-1",
        correlation_id="corr-handoff-test",
    )
    assert store.task_id not in accepted.state_snapshot["pending_handoffs"]
    assert accepted.state_snapshot["task_assignments"][store.task_id]["engine_id"] == "meta_engine"
    assert accepted.state_snapshot["task_status"][store.task_id] == "approval_required"
    assert store.task["status"] == "approval_required"
    assert recipient.calls == []
    accepted_event = next(
        event for event in store.events if event["event_type"] == "task.handoff.accepted"
    )
    assert accepted_event["actor_type"] == "operator"
    assert accepted_event["actor_id"] == "operator-1"
    assert accepted_event["recipient_id"] == "meta_engine"

    with pytest.raises(MissionTaskNotReady, match="canonical_director_approval_not_persisted"):
        await runtime.execute_approved_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            engine_id="meta_engine",
            objective="Continue the transferred task.",
            inputs={},
            operator_id="operator-1",
            idempotency_prefix="handoff-execute-after-accept",
            correlation_id="corr-handoff-test",
        )
    assert recipient.calls == []


@pytest.mark.asyncio
async def test_handoff_rejects_self_unknown_engine_and_capability_mismatch():
    store = MemoryMissionStore()
    runtime, registry, _ = await _prepare_executing_task(store)
    registry.register(FakeNativeAdapter("meta_engine", "Reviewer", capability="review.analyze"))

    with pytest.raises(MissionTransitionRejected, match="handoff_recipient_must_differ"):
        await runtime.request_handoff(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            operator_id="operator-1",
            actor_engine_id="content_intelligence",
            to_engine_id="content_intelligence",
            reason="Self handoff",
            idempotency_key="handoff-invalid-1",
            correlation_id="corr-handoff-test",
        )
    with pytest.raises(MissionTransitionRejected, match="handoff_request_engine_assignment_mismatch"):
        await runtime.request_handoff(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            operator_id="operator-1",
            actor_engine_id="meta_engine",
            to_engine_id="content_intelligence",
            reason="Not the owner",
            idempotency_key="handoff-invalid-2",
            correlation_id="corr-handoff-test",
        )
    with pytest.raises(MissionTransitionRejected, match="handoff_recipient_engine_unavailable"):
        await runtime.request_handoff(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            operator_id="operator-1",
            actor_engine_id="content_intelligence",
            to_engine_id="unknown_engine",
            reason="Unregistered recipient",
            idempotency_key="handoff-invalid-3",
            correlation_id="corr-handoff-test",
        )
    with pytest.raises(MissionTransitionRejected, match="handoff_recipient_capability_unavailable"):
        await runtime.request_handoff(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            operator_id="operator-1",
            actor_engine_id="content_intelligence",
            to_engine_id="meta_engine",
            reason="Recipient cannot perform the capability",
            idempotency_key="handoff-invalid-4",
            correlation_id="corr-handoff-test",
        )
    assert not [event for event in store.events if event["event_type"].startswith("task.handoff")]


@pytest.mark.asyncio
async def test_handoff_requires_executing_task_and_pending_acceptance():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    registry.register(FakeNativeAdapter("content_intelligence", "Owner"))
    registry.register(FakeNativeAdapter("meta_engine", "Recipient"))
    runtime = MissionOrchestrationRuntime(
        store=store,
        adapters=registry,
        task_state_callback=lambda *args: None,
    )
    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        capability="research.analyze",
        idempotency_key="handoff-assign-2",
        correlation_id="corr-handoff-test",
    )
    approved_at = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-1",
        approved_at=approved_at,
        idempotency_key=f"director-task-approval:{store.task_id}:{approved_at.isoformat()}",
        correlation_id="corr-handoff-test",
    )

    with pytest.raises(MissionTransitionRejected, match="task_must_be_executing_before_handoff"):
        await runtime.request_handoff(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            operator_id="operator-1",
            actor_engine_id="content_intelligence",
            to_engine_id="meta_engine",
            reason="Premature handoff",
            idempotency_key="handoff-premature-1",
            correlation_id="corr-handoff-test",
        )
    with pytest.raises(MissionTransitionRejected, match="handoff_not_pending"):
        await runtime.accept_handoff(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            operator_id="operator-1",
            actor_engine_id="meta_engine",
            idempotency_key="handoff-accept-without-request",
            correlation_id="corr-handoff-test",
        )


@pytest.mark.asyncio
async def test_handoff_replays_are_idempotent_and_conflicts_are_rejected():
    store = MemoryMissionStore()
    runtime, registry, _ = await _prepare_executing_task(store)
    registry.register(FakeNativeAdapter("meta_engine", "Recipient"))
    registry.register(FakeNativeAdapter("condition_engine", "Alternate recipient"))

    first = await runtime.request_handoff(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-1",
        actor_engine_id="content_intelligence",
        to_engine_id="meta_engine",
        reason="Specialist review required",
        idempotency_key="handoff-request-replay",
        correlation_id="corr-handoff-test",
    )
    replay = await runtime.request_handoff(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-1",
        actor_engine_id="content_intelligence",
        to_engine_id="meta_engine",
        reason="Specialist review required",
        idempotency_key="handoff-request-replay",
        correlation_id="corr-handoff-test",
    )
    assert replay.version == first.version
    assert sum(event["event_type"] == "task.handoff.requested" for event in store.events) == 1

    with pytest.raises(MissionRuntimeConflict, match="handoff_idempotency_key_already_used"):
        await runtime.request_handoff(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            operator_id="operator-1",
            actor_engine_id="content_intelligence",
            to_engine_id="condition_engine",
            reason="Specialist review required",
            idempotency_key="handoff-request-replay",
            correlation_id="corr-handoff-test",
        )
    with pytest.raises(MissionRuntimeConflict, match="handoff_already_pending"):
        await runtime.request_handoff(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            operator_id="operator-1",
            actor_engine_id="content_intelligence",
            to_engine_id="condition_engine",
            reason="Second recipient",
            idempotency_key="handoff-request-conflict",
            correlation_id="corr-handoff-test",
        )
    with pytest.raises(MissionRuntimeConflict, match="handoff_recipient_mismatch"):
        await runtime.accept_handoff(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            operator_id="operator-1",
            actor_engine_id="condition_engine",
            idempotency_key="handoff-accept-wrong-engine",
            correlation_id="corr-handoff-test",
        )

    accepted = await runtime.accept_handoff(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-1",
        actor_engine_id="meta_engine",
        idempotency_key="handoff-accept-replay",
        correlation_id="corr-handoff-test",
    )
    replayed_accept = await runtime.accept_handoff(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-1",
        actor_engine_id="meta_engine",
        idempotency_key="handoff-accept-replay",
        correlation_id="corr-handoff-test",
    )
    assert replayed_accept.version == accepted.version
    assert sum(event["event_type"] == "task.handoff.accepted" for event in store.events) == 1


async def _verified_single_task_runtime(store):
    registry = AdapterRegistry()
    registry.register(FakeNativeAdapter("content_intelligence", "Research completed."))
    runtime = MissionOrchestrationRuntime(
        store=store, adapters=registry, task_state_callback=lambda *args: None
    )
    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        capability="research.analyze",
        idempotency_key="history-assign-1",
        correlation_id="corr-history",
    )
    approved_at = datetime(2026, 12, 6, 9, 0, tzinfo=timezone.utc)
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-1",
        approved_at=approved_at,
        idempotency_key=f"director-task-approval:{store.task_id}:{approved_at.isoformat()}",
        correlation_id="corr-history",
    )
    await runtime.execute_approved_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        objective="Research the approved task.",
        inputs={"topic": "journal bounds"},
        operator_id="operator-1",
        idempotency_prefix="history-execute-1",
        correlation_id="corr-history",
    )
    verification_authority, verification_registry = attach_verification_source(
        runtime, store
    )
    verification_record = independent_verification(
        store,
        verification_id="history-verification-record-1",
        authority=verification_authority,
    )
    verification_registry.add_verification(verification_record)
    await runtime.verify_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        verification_ref="history-verification-1",
        actor_id="operator-1",
        idempotency_key="history-verify-1",
        correlation_id="corr-history",
        verification=verification_record,
    )
    return runtime


def _prepend_journal_pages(store, count):
    """Put `count` earlier events in front of the recorded mission history."""
    filler = [
        {
            "event_id": f"history-filler-{index}",
            "mission_id": store.mission_id,
            "scope_type": "workspace",
            "workspace_id": store.workspace_id,
            "task_id": store.task_id,
            "event_type": "task.progress",
            "idempotency_key": f"history-filler-{index}",
            "correlation_id": "corr-history",
            "sequence_number": index + 1,
            "actor_type": "director",
            "actor_id": "director",
            "payload": {},
            "evidence_refs": [],
        }
        for index in range(count)
    ]
    for offset, event in enumerate(store.events):
        event["sequence_number"] = count + offset + 1
    store.events = filler + store.events
    store.row["version"] = len(store.events)


@pytest.mark.asyncio
async def test_mission_health_reads_the_whole_journal_beyond_one_page():
    store = MemoryMissionStore()
    runtime = await _verified_single_task_runtime(store)
    _prepend_journal_pages(store, store.MAX_EVENT_READ_LIMIT)
    assert len(store.events) > store.MAX_EVENT_READ_LIMIT

    health = await runtime.assess_mission_health(
        mission_id=store.mission_id, workspace_id=store.workspace_id
    )
    assert health.classification == "HEALTHY"
    assert health.reason_codes == ("all_tasks_verified_with_complete_scoped_evidence",)
    assert len(health.evidence_event_ids) == len(store.events)

    completed = await runtime.complete_mission(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        idempotency_key="history-complete-1",
        correlation_id="corr-history",
    )
    assert completed.status == "completed"


@pytest.mark.asyncio
async def test_mission_health_reports_truncation_when_the_scan_ceiling_is_reached():
    class NarrowScanStore(MemoryMissionStore):
        MAX_EVENT_READ_LIMIT = 2
        MAX_EVENT_SCAN_LIMIT = 4

    store = NarrowScanStore()
    runtime = await _verified_single_task_runtime(store)
    assert len(store.events) > NarrowScanStore.MAX_EVENT_SCAN_LIMIT

    health = await runtime.assess_mission_health(
        mission_id=store.mission_id, workspace_id=store.workspace_id
    )
    assert health.classification == "UNESTABLISHED"
    assert "mission_event_history_incomplete_or_truncated" in health.reason_codes
    with pytest.raises(MissionTransitionRejected, match="mission_health_not_healthy:unestablished"):
        await runtime.complete_mission(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            idempotency_key="history-complete-2",
            correlation_id="corr-history",
        )


@pytest.mark.asyncio
async def test_mission_health_fails_closed_without_a_paged_event_read():
    class SinglePageStore(MemoryMissionStore):
        MAX_EVENT_READ_LIMIT = 2
        list_events_page = None

    store = SinglePageStore()
    runtime = await _verified_single_task_runtime(store)
    assert len(store.events) > SinglePageStore.MAX_EVENT_READ_LIMIT

    health = await runtime.assess_mission_health(
        mission_id=store.mission_id, workspace_id=store.workspace_id
    )
    assert health.classification == "UNESTABLISHED"
    assert "mission_event_history_incomplete_or_truncated" in health.reason_codes


@pytest.mark.asyncio
async def test_mission_health_stops_when_the_journal_cursor_does_not_advance():
    class StuckCursorStore(MemoryMissionStore):
        MAX_EVENT_READ_LIMIT = 2

        def __init__(self):
            super().__init__()
            self.page_calls = []

        async def list_events_page(
            self, *, mission_id, scope_type, workspace_id=None, after_sequence=None, limit=500
        ):
            self.page_calls.append(after_sequence)
            return [
                {"event_id": "stuck-1", "sequence_number": 1},
                {"event_id": "stuck-2", "sequence_number": 2},
            ]

    store = StuckCursorStore()
    runtime = MissionOrchestrationRuntime(store=store, adapters=AdapterRegistry())

    events, complete = await runtime._mission_event_history(
        mission_id=store.mission_id, scope_type="workspace", workspace_id=store.workspace_id
    )
    assert complete is False
    assert store.page_calls == [None, 2]
    assert [event["event_id"] for event in events] == ["stuck-1", "stuck-2", "stuck-1", "stuck-2"]


class _RecordingQuery:
    def __init__(self, table_name, calls):
        self.table_name = table_name
        self.calls = calls

    def select(self, columns):
        self.calls.append(("select", columns))
        return self

    def eq(self, column, value):
        self.calls.append(("eq", column, value))
        return self

    def is_(self, column, value):
        self.calls.append(("is_", column, value))
        return self

    def gt(self, column, value):
        self.calls.append(("gt", column, value))
        return self

    def order(self, column, desc=False):
        self.calls.append(("order", column, desc))
        return self

    def limit(self, value):
        self.calls.append(("limit", value))
        return self

    async def execute(self):
        return SimpleNamespace(data=[])


class _RecordingDirectorStore:
    def __init__(self):
        self.calls = []
        self.supabase = SimpleNamespace(table=self._table)

    def _table(self, name):
        self.calls.append(("table", name))
        return _RecordingQuery(name, self.calls)

    async def _execute_with_retry(self, operation, fn):
        return await fn()


@pytest.mark.asyncio
async def test_mission_event_page_read_is_workspace_scoped_and_sequence_cursored():
    director_store = _RecordingDirectorStore()
    store = MissionRuntimeStore(director_store)

    assert await store.list_events_page(
        mission_id="mission-1",
        scope_type="workspace",
        workspace_id="workspace-1",
        after_sequence=500,
        limit=250,
    ) == []

    assert director_store.calls == [
        ("table", "director_mission_events"),
        ("select", "*"),
        ("eq", "mission_id", "mission-1"),
        ("eq", "scope_type", "workspace"),
        ("eq", "workspace_id", "workspace-1"),
        ("gt", "sequence_number", 500),
        ("order", "sequence_number", False),
        ("limit", 250),
    ]


@pytest.mark.asyncio
async def test_mission_event_page_read_rejects_invalid_cursor_and_limit():
    store = MissionRuntimeStore(_RecordingDirectorStore())

    with pytest.raises(ValueError, match="mission_event_page_cursor_invalid"):
        await store.list_events_page(
            mission_id="mission-1",
            scope_type="workspace",
            workspace_id="workspace-1",
            after_sequence=True,
        )
    with pytest.raises(ValueError, match="mission_event_page_limit_out_of_range"):
        await store.list_events_page(
            mission_id="mission-1",
            scope_type="workspace",
            workspace_id="workspace-1",
            limit=store.MAX_EVENT_READ_LIMIT + 1,
        )


async def _run_task_to_verified(runtime, store, researcher, *, verify_key, auto_complete):
    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        capability="research.analyze",
        idempotency_key="auto-assign-1",
        correlation_id="corr-auto-complete",
    )
    approved_at = datetime(2026, 12, 6, 9, 0, tzinfo=timezone.utc)
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-auto",
        approved_at=approved_at,
        idempotency_key=f"director-task-approval:{store.task_id}:{approved_at.isoformat()}",
        correlation_id="corr-auto-complete",
    )
    await runtime.execute_approved_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        objective="Research the approved task.",
        inputs={"topic": "auto completion"},
        operator_id="operator-auto",
        idempotency_prefix="auto-execute-1",
        correlation_id="corr-auto-complete",
    )
    verification_authority, verification_registry = attach_verification_source(
        runtime, store
    )
    verification_record = independent_verification(
        store,
        verification_id=f"verification-record-{verify_key}",
        authority=verification_authority,
    )
    verification_registry.add_verification(verification_record)
    return await runtime.verify_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        verification_ref="auto-verification-ref-1",
        actor_id="operator-auto",
        idempotency_key=verify_key,
        correlation_id="corr-auto-complete",
        auto_complete=auto_complete,
        verification=verification_record,
    )


@pytest.mark.asyncio
async def test_verify_task_auto_complete_derives_mission_completion_from_outcomes():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    researcher = FakeNativeAdapter("content_intelligence", "Research completed with evidence.")
    registry.register(researcher)
    runtime = MissionOrchestrationRuntime(
        store=store, adapters=registry, task_state_callback=lambda *args: None
    )

    snapshot = await _run_task_to_verified(
        runtime, store, researcher, verify_key="auto-verify-1", auto_complete=True
    )

    assert snapshot.status == "completed"
    assert store.task["status"] == "verified"
    assert len(researcher.calls) == 1
    event_types = [event["event_type"] for event in store.events]
    assert event_types.count("mission.completed") == 1
    assert event_types.index("task.verified") < event_types.index("mission.completed")
    health = await runtime.assess_mission_health(
        mission_id=store.mission_id, workspace_id=store.workspace_id
    )
    assert health.classification == "HEALTHY"

    # An already-completed mission returns its current snapshot without a
    # second completion event, so the derived path is idempotent.
    again = await runtime.complete_mission(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        idempotency_key="auto-complete-second-call",
        correlation_id="corr-auto-complete",
    )
    assert again.status == "completed"
    assert [event["event_type"] for event in store.events].count("mission.completed") == 1


@pytest.mark.asyncio
async def test_verify_task_auto_complete_skips_when_outcomes_not_healthy():
    store = MemoryMissionStore()
    second_task_id = "task-runtime-second"
    store.row["task_ids"] = [store.task_id, second_task_id]
    store.row["state_snapshot"] = MissionStateMachine.initial_state(
        [store.task_id, second_task_id]
    )
    store.extra_tasks[second_task_id] = {
        "id": second_task_id,
        "scope_type": "workspace",
        "workspace_id": store.workspace_id,
        "status": "approval_required",
        "payload": {
            "id": second_task_id,
            "scope_type": "workspace",
            "workspace_id": store.workspace_id,
            "mission_id": store.mission_id,
            "status": "approval_required",
        },
    }
    registry = AdapterRegistry()
    researcher = FakeNativeAdapter("content_intelligence", "Research completed with evidence.")
    registry.register(researcher)
    runtime = MissionOrchestrationRuntime(
        store=store, adapters=registry, task_state_callback=lambda *args: None
    )

    snapshot = await _run_task_to_verified(
        runtime, store, researcher, verify_key="auto-verify-2", auto_complete=True
    )

    assert store.task["status"] == "verified"
    assert snapshot.status != "completed"
    assert [event["event_type"] for event in store.events].count("mission.completed") == 0
    health = await runtime.assess_mission_health(
        mission_id=store.mission_id, workspace_id=store.workspace_id
    )
    assert health.classification != "HEALTHY"


@pytest.mark.asyncio
async def test_workspace_native_plan_read_is_exactly_tenant_and_plan_scoped():
    from types import SimpleNamespace
    from services.director.orchestration.store import MissionRuntimeStore

    class Query:
        def __init__(self):
            self.filters = []
            self.selected = None

        def select(self, columns):
            self.selected = columns
            return self

        def eq(self, key, value):
            self.filters.append((key, value))
            return self

        def limit(self, count):
            self.limit_value = count
            return self

        def execute(self):
            assert self.selected == (
                "workspace_id,plan_id,plan_fingerprint,plan_payload,schema_version,objective"
            )
            assert self.filters == [
                ("workspace_id", "ws-owned"), ("plan_id", "wplan-owned")
            ]
            assert self.limit_value == 1
            return SimpleNamespace(data=[{
                "workspace_id": "ws-owned",
                "plan_id": "wplan-owned",
                "schema_version": "kdo.director.workspace-mission-plan.v1",
                "plan_fingerprint": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                "plan_payload": {
                    "workspace_id": "ws-owned",
                    "plan_fingerprint": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                    "objective": "Research only",
                },
            }])

    class Supabase:
        def __init__(self):
            self.query = Query()

        def table(self, name):
            assert name == "director_workspace_mission_plans"
            return self.query

    class Backend:
        def __init__(self):
            self.supabase = Supabase()

        async def _execute_with_retry(self, _operation, fn):
            return fn()

    backend = Backend()
    store = MissionRuntimeStore(backend)
    plan = await store.get_workspace_mission_plan(
        workspace_id="ws-owned", plan_id="wplan-owned"
    )

    assert plan["workspace_id"] == "ws-owned"
    assert plan["plan_payload"]["objective"] == "Research only"
    assert backend.supabase.query.filters == [
        ("workspace_id", "ws-owned"), ("plan_id", "wplan-owned")
    ]

    with pytest.raises(ValueError, match="workspace_mission_plan_identity_required"):
        await store.get_workspace_mission_plan(workspace_id="", plan_id="wplan-owned")


@pytest.mark.asyncio
async def test_policy_admitted_planned_task_allows_advisory_agents_but_not_governed_assignment():
    store = MemoryMissionStore()
    store.task["status"] = "planned"
    store.task["payload"]["status"] = "planned"
    registry = AdapterRegistry()
    researcher = FakeNativeAdapter(
        "content_intelligence",
        "Read-only evidence gathered for the admitted mission.",
    )
    registry.register(researcher)
    runtime = MissionOrchestrationRuntime(store=store, adapters=registry)

    with pytest.raises(MissionTaskNotReady, match="canonical_task_not_awaiting_approval"):
        await runtime.assign_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            engine_id="content_intelligence",
            capability="research.analyze",
            idempotency_key="assign-policy-admitted",
            correlation_id="corr-policy-admitted",
        )

    await runtime.spawn_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        agent_id="swarm-policy-admitted",
        engine_id="content_intelligence",
        capability="research.analyze",
        role="Read-only evidence researcher",
        estimated_tokens=500,
        idempotency_key="spawn-policy-admitted",
        correlation_id="corr-policy-admitted",
    )
    result = await runtime.execute_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_id="swarm-policy-admitted",
        objective="Collect evidence only; do not perform external actions.",
        inputs={"topic": "brand research"},
        idempotency_prefix="run-policy-admitted",
        correlation_id="corr-policy-admitted",
    )

    assert result.authority == "none"
    assert store.task["status"] == "planned"
    assert store.task["payload"].get("execution_authority_granted") is not True
    assert len(researcher.calls) == 1



def _seed_advisory_draft_dependency(
    store,
    *,
    dependency_status="planned",
    agent_status="completed",
    contribution_status="completed",
    allow_source=True,
    allow_specialist=True,
):
    dependency_id = "task-research-dependency"
    store.row["task_ids"] = [store.task_id, dependency_id]
    store.row["state_snapshot"] = MissionStateMachine.initial_state(
        [store.task_id, dependency_id]
    )
    state = store.row["state_snapshot"]
    store.task["status"] = "planned"
    store.task["payload"].update({
        "status": "planned",
        "engine_id": "content_drafting",
        "capability": "content.draft_text",
        "depends_on": [dependency_id],
        "allowed_specialists": [{
            "engine_id": "content_drafting",
            "capability": "content.draft_text",
        }],
    })
    dependency_payload = {
        "id": dependency_id,
        "scope_type": "workspace",
        "workspace_id": store.workspace_id,
        "mission_id": store.mission_id,
        "status": dependency_status,
        "engine_id": "content_intelligence",
        "capability": "research.analyze",
        "allowed_specialists": (
            [{"engine_id": "content_intelligence", "capability": "research.analyze"}]
            if allow_specialist else []
        ),
    }
    store.extra_tasks[dependency_id] = {
        "id": dependency_id,
        "scope_type": "workspace",
        "workspace_id": store.workspace_id,
        "status": dependency_status,
        "payload": dependency_payload,
    }
    if allow_source:
        summary = "Research found that durable state improves recoverability."
        state["agents"]["research-agent"] = {
            "agent_id": "research-agent",
            "task_id": dependency_id,
            "engine_id": "content_intelligence",
            "capability": "research.analyze",
            "status": agent_status,
            "estimated_tokens": 1000,
            "created_by": "director",
            "created_at": "2026-12-10T10:00:00+00:00",
            "finished_at": "2026-12-10T10:01:00+00:00",
            "contribution": {
                "status": contribution_status,
                "summary": summary,
                "findings": ["Persisted state supports restart recovery."],
                "recommendations": ["Keep task provenance visible."],
                "limitations": ["Advisory result; source material is not independently verified."],
                "evidence": [{
                    "ref": "source:research-17",
                    "title": "Durable workflow state",
                    "url": "https://example.invalid/research-17",
                }],
                "confidence": 0.8,
                "usage_tokens": 100,
                "provider_calls": 1,
                "recorded_at": "2026-12-10T10:01:00+00:00",
                "authority": "none",
                "side_effect_class": "advisory_only",
            },
        }
        state["task_results"][dependency_id] = {
            "agent_contributions": [{
                "agent_id": "research-agent",
                "engine_id": "content_intelligence",
                "capability": "research.analyze",
                "status": contribution_status,
                "summary": summary,
                "evidence_refs": ["source:research-17"],
                "authority": "none",
                "side_effect_class": "advisory_only",
            }],
        }
    state["agents"]["draft-agent"] = {
        "agent_id": "draft-agent",
        "task_id": store.task_id,
        "engine_id": "content_drafting",
        "capability": "content.draft_text",
        "role": "text drafter",
        "status": "spawned",
        "estimated_tokens": 1000,
        "created_by": "director",
        "created_at": "2026-12-10T10:02:00+00:00",
        "finished_at": "",
    }
    return dependency_id


@pytest.mark.asyncio
async def test_text_draft_can_consume_completed_advisory_dependency_without_completing_task():
    store = MemoryMissionStore()
    _seed_advisory_draft_dependency(store)
    adapter = FakeNativeAdapter(
        "content_drafting", "A practical caption based on the research summary.",
        capability="content.draft_text",
    )
    registry = AdapterRegistry()
    registry.register(adapter)
    runtime = MissionOrchestrationRuntime(store=store, adapters=registry)

    dependency_context = await runtime.ensure_task_dependencies_ready(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
    )
    assert dependency_context[0]["task_id"] == "task-research-dependency"
    assert dependency_context[0]["status"] == "advisory_completed"

    result = await runtime.execute_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_id="draft-agent",
        objective="Draft a caption using the available research.",
        inputs={"topic": "Reliable workflows", "source_material": "Brand voice: direct."},
        idempotency_prefix="draft-with-research",
        correlation_id="corr-draft-with-research",
    )
    assert result.status == "completed"
    assert result.authority == "none"
    assert result.side_effect_class == "read_only"
    assert len(adapter.calls) == 1
    source_material = adapter.calls[0].inputs["source_material"]
    assert "Brand voice: direct." in source_material
    assert "Research found that durable state improves recoverability." in source_material
    assert "not raw source documents or independent verification" in source_material
    assert store.task["status"] == "planned"
    assert store.extra_tasks["task-research-dependency"]["status"] == "planned"
    assert store.row["state_snapshot"]["task_status"][store.task_id] == "approval_required"
    assert store.row["state_snapshot"]["task_status"]["task-research-dependency"] == "approval_required"

    event = next(
        item for item in store.events
        if item["event_type"] == "agent.contribution.recorded"
        and item["task_id"] == store.task_id
    )
    assert event["payload"]["advisory_dependency_context"][0]["task_id"] == "task-research-dependency"
    assert not any(item["event_type"] == "task.completed" for item in store.events)
    assert not any(item["event_type"] == "task.approved" for item in store.events)

    # Replays use the dependency context persisted with the original contribution,
    # not a newly changed upstream summary.
    store.row["state_snapshot"]["agents"]["research-agent"]["contribution"]["summary"] = "Changed after the draft completed."
    store.row["state_snapshot"]["task_results"]["task-research-dependency"]["agent_contributions"][0]["summary"] = "Changed after the draft completed."
    replay = await runtime.execute_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_id="draft-agent",
        objective="Draft a caption using the available research.",
        inputs={"topic": "Reliable workflows", "source_material": "Brand voice: direct."},
        idempotency_prefix="draft-with-research",
        correlation_id="corr-draft-with-research",
    )
    assert replay.status == "completed"
    assert len(adapter.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "dependency_status,agent_status,contribution_status,allow_source,allow_specialist",
    [
        ("planned", "running", "completed", True, True),
        ("planned", "completed", "partial", True, True),
        ("failed", "completed", "completed", True, True),
        ("planned", "completed", "completed", False, True),
        ("planned", "completed", "completed", True, False),
    ],
)
async def test_text_draft_rejects_incomplete_or_untrusted_advisory_dependencies(
    dependency_status, agent_status, contribution_status, allow_source, allow_specialist
):
    store = MemoryMissionStore()
    _seed_advisory_draft_dependency(
        store,
        dependency_status=dependency_status,
        agent_status=agent_status,
        contribution_status=contribution_status,
        allow_source=allow_source,
        allow_specialist=allow_specialist,
    )
    runtime = MissionOrchestrationRuntime(store=store, adapters=AdapterRegistry())
    with pytest.raises(MissionTaskNotReady, match="mission_dependency_not_completed"):
        await runtime.ensure_task_dependencies_ready(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
        )
    assert store.task["status"] == "planned"


@pytest.mark.asyncio
async def test_registered_research_specialist_can_consume_completed_advisory_dependency():
    store = MemoryMissionStore()
    _seed_advisory_draft_dependency(store)
    store.task["payload"]["engine_id"] = "content_intelligence"
    store.task["payload"]["capability"] = "research.analyze"
    store.task["payload"]["allowed_specialists"] = [{
        "engine_id": "content_intelligence",
        "capability": "research.analyze",
    }]
    runtime = MissionOrchestrationRuntime(store=store, adapters=AdapterRegistry())
    context = await runtime.ensure_task_dependencies_ready(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
    )
    assert len(context) == 1
    assert context[0]["task_id"] == "task-research-dependency"
    assert context[0]["status"] == "advisory_completed"
    assert store.task["status"] == "planned"


@pytest.mark.asyncio
async def test_native_verifier_loads_trusted_evidence_into_director_registry():
    import hashlib
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from services.director.evidence_verification import (
        EvidenceRecord,
        EvidenceRegistry,
        VerificationAuthority,
        sign_verification_record,
    )

    store = MemoryMissionStore()
    adapter = FakeNativeAdapter("content_intelligence", "Drafted from workspace material.")
    registry = AdapterRegistry()
    registry.register(adapter)

    evidence_id = "ev-0123456789abcdef0123456789abcdef"
    evidence = EvidenceRecord(
        evidence_id=evidence_id,
        workspace_id=store.workspace_id,
        mission_id=store.mission_id,
        task_id=store.task_id,
        source="kdo_system_testing_evidence",
        source_type="kdo_testing_evidence_chain",
        content_hash="sha256:" + ("a" * 64),
        observed_at="2026-12-25T00:00:00+00:00",
        trust_class="verified_primary",
        provenance={"chain_verified_from_genesis": True},
    )
    signing_key = Ed25519PrivateKey.generate()
    authority = VerificationAuthority(
        trusted_verifiers={"independent-reviewer": signing_key.public_key()}
    )

    class EvidenceSource:
        calls = []
        async def load_task_evidence(self, *, workspace_id, mission_id, task_id):
            self.calls.append((workspace_id, mission_id, task_id))
            return (evidence,)

    class NativeVerifier:
        async def request_verification(
            self, *, workspace_id, mission_id, task_id, verification_id
        ):
            unsigned = build_verification_record(
                verification_id=verification_id,
                workspace_id=workspace_id,
                mission_id=mission_id,
                task_id=task_id,
                verifier_id="independent-reviewer",
                producer_id="content_intelligence",
                method="independent_review",
                independent=True,
                evidence_refs=(evidence_id,),
                checked_evidence_hashes=(
                    "sha256:" + hashlib.sha256(evidence_id.encode("utf-8")).hexdigest(),
                ),
                result="PASS",
                reason="The independent review confirmed the task evidence.",
            )
            return sign_verification_record(
                unsigned, signing_key, signer_key_id="independent-reviewer"
            )

    evidence_source = EvidenceSource()
    evidence_registry = EvidenceRegistry(verification_authority=authority)
    runtime = MissionOrchestrationRuntime(
        store=store,
        adapters=registry,
        task_state_callback=lambda *args: None,
        verification_authority=authority,
        evidence_registry=evidence_registry,
        evidence_source=evidence_source,
        native_verification_client=NativeVerifier(),
    )
    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        capability="research.analyze",
        idempotency_key="native-assign",
        correlation_id="corr-native-verify",
    )
    approved_at = datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc)
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-native-test",
        approved_at=approved_at,
        idempotency_key="native-approve",
        correlation_id="corr-native-verify",
    )
    await runtime.execute_approved_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        objective="Prepare the task output.",
        inputs={"topic": "workspace material"},
        operator_id="operator-native-test",
        idempotency_prefix="native-execute",
        correlation_id="corr-native-verify",
    )
    task_result = store.row["state_snapshot"]["task_results"][store.task_id]
    task_result["evidence_refs"] = [f"kdo.testing.evidence:{evidence_id}"]
    store.row["state_snapshot"]["task_results"][store.task_id] = task_result
    store.row["state_snapshot"]["evidence_refs"] = [{
        "task_id": store.task_id,
        "ref": f"kdo.testing.evidence:{evidence_id}",
    }]

    snapshot = await runtime.verify_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        verification_ref="native-verification-ref",
        actor_id="operator-native-test",
        idempotency_key="native-verify",
        correlation_id="corr-native-verify",
    )

    assert store.task["status"] == "verified"
    assert evidence_source.calls == [(store.workspace_id, store.mission_id, store.task_id)]
    assert evidence_registry.get_evidence(evidence_id) == evidence
    assert runtime.trusted_evidence_source_connected is True
