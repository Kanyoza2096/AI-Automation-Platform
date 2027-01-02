"""The common mission intake contract.

An engine submits intent; the colony owns the work. These tests pin both halves:
what intake accepts and refuses, and that whatever it accepts becomes claimable
board work an agent can complete with no Director involved.

No external effect is mocked because none is reached: intake never calls a
provider, a publisher or the Action Kernel.
"""
from __future__ import annotations

import asyncio

import pytest

from services.director.orchestration.agent_loop import run_colony_agent
from services.director.orchestration.mission_intake import (
    INTAKE_CONTRACT_VERSION,
    REJECT_AUTHORIZATION_MISSING,
    REJECT_CAPABILITY_INVALID,
    REJECT_DUPLICATE_CONFLICT,
    REJECT_IDEMPOTENCY_MISSING,
    REJECT_OBJECTIVE_MISSING,
    REJECT_PLAN_UNBOUND,
    REJECT_PRIORITY_INVALID,
    REJECT_PRODUCER_NOT_AUTHORIZED,
    REJECT_PRODUCER_SPOOFED,
    REJECT_VERSION_UNSUPPORTED,
    REJECT_WORKSPACE_MISMATCH,
    TRUSTED_PRODUCERS,
    MissionIntakeService,
    plan_intake_work,
    request_fingerprint,
    validate_intake_payload,
)
from services.director.orchestration.task_board import BoardClaim, BoardTask, evaluate_board

WS = "ws-primary"


def payload(**overrides):
    base = {
        "contract_version": INTAKE_CONTRACT_VERSION,
        "idempotency_key": "brief-gospel-page-1",
        "objective": "Publish a devotional post for the gospel page",
        "expected_outcome": "One approved, scheduled post",
        "requested_capabilities": ["content_engine", "quality_gate"],
        "priority": "normal",
        "authorization_ref": "approval:brand-1:daily-slot",
    }
    base.update(overrides)
    return base


class MemorySink:
    """Stands in for the mission store's atomic admission."""

    requires_plan_binding = False

    def __init__(self):
        self.admissions: list[dict] = []

    async def admit_workspace_mission(self, **kwargs):
        self.admissions.append(kwargs)
        return {"mission_id": kwargs["mission_id"]}


class PlanBoundSink(MemorySink):
    """Mirrors the real store, whose schema requires plan_id."""

    requires_plan_binding = True


def validated(overrides_payload=None, **overrides):
    """A request that must be accepted; failing loudly here keeps the type narrow."""
    document = overrides_payload if overrides_payload is not None else payload(**overrides)
    request, reasons = validate_intake_payload(
        document, trusted_producer_id="scheduler", trusted_workspace_id=WS
    )
    assert request is not None and reasons == ()
    return request

CATALOGUE = (
    "topic_selector",
    "content_engine",
    "quality_gate",
    "publisher",
)


def service(sink=None, catalogue=CATALOGUE):
    return MissionIntakeService(sink=sink, capability_catalogue=catalogue)


# --- multiple native producers ---------------------------------------------


@pytest.mark.parametrize("producer", ["scheduler", "brand_scheduler", "kdo_system_testing"])
def test_each_trusted_producer_can_introduce_a_mission(producer):
    sink = MemorySink()

    async def go():
        return await service(sink).submit(
            payload(idempotency_key=f"key-{producer}"),
            trusted_producer_id=producer,
            trusted_workspace_id=WS,
        )

    receipt = asyncio.run(go())

    assert receipt.accepted is True
    assert receipt.produced_by == producer
    assert sink.admissions[0]["workspace_id"] == WS


def test_producers_with_distinct_keys_produce_distinct_missions():
    async def go():
        svc = service()
        first = await svc.submit(payload(idempotency_key="a"), trusted_producer_id="scheduler", trusted_workspace_id=WS)
        second = await svc.submit(payload(idempotency_key="b"), trusted_producer_id="brand_scheduler", trusted_workspace_id=WS)
        return first, second

    first, second = asyncio.run(go())
    assert first.mission_id != second.mission_id


# --- authorization of the producer -----------------------------------------


def test_an_untrusted_producer_is_rejected_and_nothing_is_admitted():
    sink = MemorySink()

    async def go():
        return await service(sink).submit(
            payload(), trusted_producer_id="random_engine", trusted_workspace_id=WS
        )

    receipt = asyncio.run(go())

    assert receipt.accepted is False
    assert REJECT_PRODUCER_NOT_AUTHORIZED in receipt.reason_codes
    assert sink.admissions == []
    assert receipt.to_operator_view()["grants_execution_authority"] is False


def test_a_payload_claiming_another_producer_is_rejected_not_trusted():
    async def go():
        return await service().submit(
            payload(produced_by="scheduler"),
            trusted_producer_id="kdo_system_testing",
            trusted_workspace_id=WS,
        )

    receipt = asyncio.run(go())

    assert receipt.accepted is False
    assert REJECT_PRODUCER_SPOOFED in receipt.reason_codes


def test_every_trusted_producer_is_a_declared_engine_not_a_wildcard():
    assert "*" not in TRUSTED_PRODUCERS
    assert "scheduler" in TRUSTED_PRODUCERS


# --- workspace / tenant isolation ------------------------------------------


def test_a_payload_for_another_workspace_is_rejected():
    async def go():
        return await service().submit(
            payload(workspace_id="ws-other"),
            trusted_producer_id="scheduler",
            trusted_workspace_id=WS,
        )

    receipt = asyncio.run(go())

    assert receipt.accepted is False
    assert REJECT_WORKSPACE_MISMATCH in receipt.reason_codes


def test_the_same_key_in_two_workspaces_yields_two_isolated_missions():
    async def go():
        svc = service()
        first = await svc.submit(payload(), trusted_producer_id="scheduler", trusted_workspace_id="ws-a")
        second = await svc.submit(payload(), trusted_producer_id="scheduler", trusted_workspace_id="ws-b")
        return first, second

    first, second = asyncio.run(go())
    assert first.mission_id != second.mission_id
    assert first.workspace_id == "ws-a"
    assert second.workspace_id == "ws-b"


# --- malformed submissions --------------------------------------------------


@pytest.mark.parametrize(
    "bad, reason",
    [
        (payload(contract_version="mission-intake.v0"), REJECT_VERSION_UNSUPPORTED),
        (payload(idempotency_key=""), REJECT_IDEMPOTENCY_MISSING),
        (payload(objective=""), REJECT_OBJECTIVE_MISSING),
        (payload(requested_capabilities=[]), REJECT_CAPABILITY_INVALID),
        (payload(requested_capabilities="content_engine"), REJECT_CAPABILITY_INVALID),
        (payload(priority="urgent"), REJECT_PRIORITY_INVALID),
        (payload(authorization_ref=""), REJECT_AUTHORIZATION_MISSING),
        (payload(context_refs={"not": "a list"}), "references_invalid"),
    ],
)
def test_malformed_submissions_are_rejected_with_a_reason(bad, reason):
    async def go():
        return await service().submit(
            bad, trusted_producer_id="scheduler", trusted_workspace_id=WS
        )

    receipt = asyncio.run(go())

    assert receipt.accepted is False
    assert reason in receipt.reason_codes


def test_a_non_object_payload_is_rejected():
    async def go():
        return await service().submit(
            ["not", "a", "mapping"], trusted_producer_id="scheduler", trusted_workspace_id=WS
        )

    receipt = asyncio.run(go())
    assert receipt.accepted is False
    assert receipt.reason_codes == ("payload_must_be_object",)


# --- idempotency and retries ------------------------------------------------


def test_retrying_the_same_submission_admits_once():
    sink = MemorySink()

    async def go():
        svc = service(sink)
        first = await svc.submit(payload(), trusted_producer_id="scheduler", trusted_workspace_id=WS)
        second = await svc.submit(payload(), trusted_producer_id="scheduler", trusted_workspace_id=WS)
        return first, second

    first, second = asyncio.run(go())

    assert first.accepted and second.accepted
    assert first.duplicate is False and second.duplicate is True
    assert first.mission_id == second.mission_id
    assert len(sink.admissions) == 1


def test_reusing_a_key_for_different_work_is_refused():
    sink = MemorySink()

    async def go():
        svc = service(sink)
        await svc.submit(payload(), trusted_producer_id="scheduler", trusted_workspace_id=WS)
        return await svc.submit(
            payload(objective="Something else entirely"),
            trusted_producer_id="scheduler",
            trusted_workspace_id=WS,
        )

    receipt = asyncio.run(go())

    assert receipt.accepted is False
    assert REJECT_DUPLICATE_CONFLICT in receipt.reason_codes
    assert len(sink.admissions) == 1


def test_concurrent_identical_submissions_admit_exactly_once():
    """Ten engines racing the same key must not create ten missions."""
    sink = MemorySink()

    async def go():
        svc = service(sink)
        return await asyncio.gather(
            *[
                svc.submit(payload(), trusted_producer_id="scheduler", trusted_workspace_id=WS)
                for _ in range(10)
            ]
        )

    receipts = asyncio.run(go())

    assert all(receipt.accepted for receipt in receipts)
    assert len({receipt.mission_id for receipt in receipts}) == 1
    assert len(sink.admissions) == 1


def test_concurrent_distinct_submissions_all_admit():
    sink = MemorySink()

    async def go():
        svc = service(sink)
        return await asyncio.gather(
            *[
                svc.submit(
                    payload(idempotency_key=f"key-{index}"),
                    trusted_producer_id="scheduler",
                    trusted_workspace_id=WS,
                )
                for index in range(8)
            ]
        )

    receipts = asyncio.run(go())

    assert len({receipt.mission_id for receipt in receipts}) == 8
    assert len(sink.admissions) == 8


# --- capability and reference propagation ---------------------------------


def test_requested_capabilities_become_claimable_work():
    request = validated(payload(requested_capabilities=["topic_selector", "content_engine", "quality_gate", "publisher"]))

    tasks = plan_intake_work(request)

    assert [task.capability for task in tasks] == [
        "topic_selector", "content_engine", "quality_gate", "publisher",
    ]
    assert all(task.status == "available" for task in tasks)
    # intake names no agent and imposes no ordering
    assert all(task.depends_on == () for task in tasks)
    # a review-shaped capability is flagged as review work
    review = [task for task in tasks if task.capability == "quality_gate"][0]
    assert review.requires_review is True


def test_duplicate_capabilities_collapse_to_one_task():
    request = validated(payload(requested_capabilities=["content_engine", "content_engine"]))
    assert len(plan_intake_work(request)) == 1


def test_context_dependency_and_evidence_references_are_carried():
    request = validated(
        dependency_refs=["mission:prior-1"],
        context_refs=["kb://scripture/john-3-16"],
        evidence_refs=["snapshot:abc"],
        constraints=["no web research for kb-only topics"],
        brand_id="brand-gospel",
    )

    assert request.dependency_refs == ("mission:prior-1",)
    assert request.context_refs == ("kb://scripture/john-3-16",)
    assert request.evidence_refs == ("snapshot:abc",)
    assert request.constraints == ("no web research for kb-only topics",)
    assert request.brand_id == "brand-gospel"


def test_the_fingerprint_changes_when_the_request_changes():
    first = validated(payload())
    second = validated(payload(objective="A different objective"))

    assert request_fingerprint(first) != request_fingerprint(second)
    assert len(request_fingerprint(first)) == 64


# --- the mission store coupling, stated not hidden ------------------------


def test_a_plan_requiring_store_refuses_an_unbound_submission():
    sink = PlanBoundSink()

    async def go():
        return await service(sink).submit(
            payload(), trusted_producer_id="scheduler", trusted_workspace_id=WS
        )

    receipt = asyncio.run(go())

    assert receipt.accepted is False
    assert REJECT_PLAN_UNBOUND in receipt.reason_codes
    assert sink.admissions == []


def test_a_bound_submission_is_admitted_by_a_plan_requiring_store():
    sink = PlanBoundSink()

    async def go():
        return await service(sink).submit(
            payload(plan_id="plan-1"), trusted_producer_id="scheduler", trusted_workspace_id=WS
        )

    receipt = asyncio.run(go())

    assert receipt.accepted is True
    assert sink.admissions[0]["plan_id"] == "plan-1"
    assert len(sink.admissions[0]["request_fingerprint"]) == 64


# --- the colony picks the work up, with no Director -----------------------


def test_intake_work_is_discoverable_by_an_agent():
    request = validated(payload())
    tasks = plan_intake_work(request)

    view = evaluate_board(tasks=tasks, agent_capabilities=["quality_gate"])

    assert [item.capability for item in view.claimable] == ["quality_gate"]


def test_a_mission_submitted_by_an_engine_completes_with_no_director():
    """Intake -> board -> agent loop -> completed. No Director anywhere."""

    class LoopBoard:
        def __init__(self, tasks):
            self.tasks = {task.task_id: task for task in tasks}
            self.claims: dict[str, dict] = {}
            self.executed: list[str] = []
            self.attempts: set[str] = set()

        async def read_board(self, *, workspace_id, mission_id):
            return (
                tuple(self.tasks.values()),
                tuple(
                    BoardClaim(row["task_id"], key, row["owner_id"], row["status"], row["expiry"])
                    for key, row in self.claims.items()
                ),
            )

        async def mark_task(self, *, task_id, status, artifact_id=None):
            existing = self.tasks[task_id]
            self.tasks[task_id] = BoardTask(
                existing.task_id, existing.capability, status, existing.depends_on,
                existing.requires_review, artifact_id or existing.artifact_id,
            )

        async def claim_colony_work(self, *, work_key, task_id, owner_id, attempt_id, **_kwargs):
            if attempt_id in self.attempts or work_key in self.claims:
                return None
            self.attempts.add(attempt_id)
            self.claims[work_key] = {
                "task_id": task_id, "owner_id": owner_id, "status": "active",
                "expiry": None,
            }
            return {"claim_id": "clm-1", "status": "active"}

        async def release_colony_work(self, *, claim_id, owner_id):
            self.claims.pop(claim_id, None)
            return {"status": "released"}

    async def go():
        svc = service()
        receipt = await svc.submit(
            payload(), trusted_producer_id="scheduler", trusted_workspace_id=WS
        )
        assert receipt.accepted

        request = validated(payload())
        board = LoopBoard(plan_intake_work(request))

        async def executor(work, *, agent_id, attempt_id):
            board.executed.append(work.task_id)
            return {"task_id": work.task_id, "artifact_id": f"art-{work.capability}"}

        report = await run_colony_agent(
            agent_id="agent-a",
            workspace_id=WS,
            mission_id=receipt.mission_id,
            capabilities=["content_engine", "quality_gate"],
            source=board,
            executor=executor,
            claimer=board,
            lease_seconds=60,
            max_cycles=4,
            base_backoff_seconds=0.0,
            max_backoff_seconds=0.0,
        )
        return receipt, report, board

    receipt, report, board = asyncio.run(go())

    assert report.completed == 2
    assert sorted(board.executed) == sorted(
        [task_id for task_id in board.tasks if "content_engine" in task_id or "quality_gate" in task_id]
    )
    assert all(task.status == "completed" for task in board.tasks.values())


def test_an_intake_receipt_grants_no_authority():
    async def go():
        return await service().submit(
            payload(requested_capabilities=["publisher"]),
            trusted_producer_id="scheduler",
            trusted_workspace_id=WS,
        )

    view = asyncio.run(go()).to_operator_view()

    assert view["accepted"] is True
    assert view["grants_execution_authority"] is False
    assert view["grants_publish_authority"] is False


def test_correlation_exposes_the_board_work_for_a_mission():
    async def go():
        svc = service()
        receipt = await svc.submit(
            payload(), trusted_producer_id="scheduler", trusted_workspace_id=WS
        )
        return receipt, svc.tasks_for_mission(receipt.mission_id)

    receipt, tasks = asyncio.run(go())

    assert len(tasks) == 2
    assert all(item["task_id"].startswith(receipt.mission_id) for item in tasks)


# --- capability validation against the workforce catalogue ----------------


def test_an_undeclared_capability_is_rejected_not_turned_into_work():
    """A typo must not become a task nobody can ever claim."""

    async def go():
        return await service().submit(
            payload(requested_capabilities=["content_engine", "conten_engine"]),
            trusted_producer_id="scheduler",
            trusted_workspace_id=WS,
        )

    receipt = asyncio.run(go())

    assert receipt.accepted is False
    assert receipt.tasks == ()
    assert receipt.reason_codes[0].startswith("capabilities_not_declared_in_workforce:")
    assert "conten_engine" in receipt.reason_codes[0]


def test_every_undeclared_capability_is_named_in_the_rejection():
    async def go():
        return await service().submit(
            payload(requested_capabilities=["nope_one", "content_engine", "nope_two"]),
            trusted_producer_id="scheduler",
            trusted_workspace_id=WS,
        )

    reason = asyncio.run(go()).reason_codes[0]

    assert "nope_one,nope_two" in reason


def test_without_a_catalogue_intake_fails_closed():
    async def go():
        return await MissionIntakeService().submit(
            payload(), trusted_producer_id="scheduler", trusted_workspace_id=WS
        )

    receipt = asyncio.run(go())

    assert receipt.accepted is False
    assert receipt.reason_codes == ("capability_catalogue_unavailable",)
    assert receipt.tasks == ()


def test_a_declared_capability_set_is_accepted():
    async def go():
        return await service().submit(
            payload(requested_capabilities=["topic_selector", "content_engine"]),
            trusted_producer_id="brand_scheduler",
            trusted_workspace_id=WS,
        )

    receipt = asyncio.run(go())
    assert receipt.accepted is True
    assert len(receipt.tasks) == 2


# --- references are propagated, and labelled as unenforced ----------------


def test_references_are_propagated_into_every_task_row():
    async def go():
        return await service().submit(
            payload(
                constraints=["no web research for kb-only topics"],
                context_refs=["kb://scripture/john-3-16"],
                evidence_refs=["snapshot:abc"],
                dependency_refs=["mission:prior-1"],
                brand_id="brand-gospel",
            ),
            trusted_producer_id="brand_scheduler",
            trusted_workspace_id=WS,
        )

    receipt = asyncio.run(go())
    assert receipt.accepted is True

    for task in receipt.tasks:
        grounding = task["grounding"]
        assert grounding["constraints"] == ["no web research for kb-only topics"]
        assert grounding["context_refs"] == ["kb://scripture/john-3-16"]
        assert grounding["evidence_refs"] == ["snapshot:abc"]
        assert grounding["dependency_refs"] == ["mission:prior-1"]
        assert grounding["brand_id"] == "brand-gospel"
        assert grounding["origin_engine"] == "brand_scheduler"
        assert grounding["intake_contract_version"] == INTAKE_CONTRACT_VERSION
        # intake transports constraints; it does not pretend to enforce them
        assert grounding["enforcement"] == "transported_only"


def test_a_submission_without_references_still_records_the_grounding_shape():
    async def go():
        return await service().submit(
            payload(), trusted_producer_id="scheduler", trusted_workspace_id=WS
        )

    grounding = asyncio.run(go()).tasks[0]["grounding"]
    assert grounding["constraints"] == []
    assert grounding["enforcement"] == "transported_only"


# --- the durable adapter ---------------------------------------------------


class RpcRecorder:
    def __init__(self, reply):
        self.calls = []
        self._reply = reply

    async def __call__(self, name, params):
        self.calls.append((name, params))
        return self._reply


def test_the_durable_sink_calls_the_colony_admission_rpc():
    from services.director.orchestration.mission_intake import ColonyMissionRpcSink

    reply = {"mission_id": "mis_abc", "task_ids": ["mis_abc:content_engine"], "plan_id": None}
    rpc = RpcRecorder(reply)

    async def go():
        return await service(ColonyMissionRpcSink(rpc)).submit(
            payload(), trusted_producer_id="scheduler", trusted_workspace_id=WS
        )

    receipt = asyncio.run(go())

    assert receipt.accepted is True
    name, params = rpc.calls[0]
    assert name == "stage_colony_mission"
    assert params["p_origin_engine"] == "scheduler"
    assert params["p_contract_version"] == INTAKE_CONTRACT_VERSION
    assert params["p_request_fingerprint"] == receipt.request_fingerprint
    assert params["p_mission_id"] == receipt.mission_id
    # a colony mission carries no plan
    assert "p_plan_id" not in params


def test_the_durable_sink_does_not_require_a_plan():
    from services.director.orchestration.mission_intake import ColonyMissionRpcSink

    assert ColonyMissionRpcSink(RpcRecorder({})).requires_plan_binding is False


def test_an_rpc_error_is_reported_as_a_refusal_not_a_success():
    from services.director.orchestration.mission_intake import ColonyMissionRpcSink

    rpc = RpcRecorder({"error": "colony_mission_admission_conflict"})

    async def go():
        return await service(ColonyMissionRpcSink(rpc)).submit(
            payload(), trusted_producer_id="scheduler", trusted_workspace_id=WS
        )

    receipt = asyncio.run(go())

    assert receipt.accepted is False
    assert "admission_refused_by_store" in receipt.reason_codes


def test_a_supabase_style_list_response_is_unwrapped():
    from services.director.orchestration.mission_intake import ColonyMissionRpcSink

    class Response:
        data: list[dict] = [{"mission_id": "mis_listed", "task_ids": [], "plan_id": None}]

    async def rpc(_name, _params):
        return Response()

    async def go():
        return await service(ColonyMissionRpcSink(rpc)).submit(
            payload(), trusted_producer_id="scheduler", trusted_workspace_id=WS
        )

    assert asyncio.run(go()).accepted is True


def test_the_durable_sink_holds_no_retry_state_of_its_own():
    from services.director.orchestration.mission_intake import ColonyMissionRpcSink

    sink = ColonyMissionRpcSink(RpcRecorder({"mission_id": "m", "task_ids": []}))
    # no per-key cache: correctness is the database's primary key, so the
    # object stays stateless and a restart cannot change the outcome
    assert not [name for name in vars(sink) if not name.startswith("_")]
    assert list(vars(sink)) == ["_rpc"]
