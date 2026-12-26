"""Activation-gate contract for autonomous scheduled content publishing.

The programme goal is: every active brand discovered from the workspace registry
uses the shared Scheduler -> Director -> Swarm -> governed publish handoff, with
no per-brand allowlist and no per-post human approval.

This module locks the *chain of independent gates* that must all hold before a
normal scheduled post can reach that handoff, and proves that none of them can
be collapsed into another:

1. Discovery is workspace-scoped and allowlist-free. It is NOT publishing
   authority, so a route-eligible brand still reports ``publishing_authority``
   false. That field is telemetry, not a blocker.
2. A due scheduled slot produces a deterministic, tenant-scoped request whose
   governance explicitly withholds external-action authority.
3. Director workload dispatch is separately gated by the global dispatch flag
   and by the workspace-scoped active brand record; neither grants publishing.
4. Policy admission is a precondition: a proposal that is not explicitly
   pre-authorised never becomes a mission and never dispatches.
5. The governed publish handoff is only requested after a confirmed advisory
   finalization, and never when a worker wave is uncertain. Authority stays
   false in every receipt.

The manual hold in ``_process_queued_manual_jobs`` is the intentional
separation of legacy manual jobs from the shared route; it must not block a due
scheduled slot.
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
)

from models.brand import Brand, BrandStatus
from scheduler.brand_discovery import discover_workspace_brands, resolve_workspace_ids
from scheduler.brand_scheduler import BrandScheduler
from services.content_routing import (
    LEGACY_BRAND_ALLOWLIST_ENV,
    evaluate_brand_content_eligibility,
)
from services.director.scheduled_mission_processor import (
    ScheduledMissionProposalProcessor,
)
from services.director.scheduled_mission_requests import (
    build_scheduled_mission_request,
    validate_scheduled_mission_request,
)
from services.director_workload_identity_client import DirectorWorkloadClient

_DRAFT = ("content_drafting", "content.draft_text")
_KB_RETRIEVE = ("knowledge_base", "knowledge.retrieve_brand_material")


def _brand(
    brand_id: str,
    workspace_id: str,
    *,
    status: BrandStatus = BrandStatus.ACTIVE,
    name: str = "Test Brand",
) -> Brand:
    return Brand(
        id=brand_id,
        workspace_id=workspace_id,
        name=name,
        slug=brand_id,
        status=status,
        ai_profile_id="profile-1",
    )


class _WorkspaceRepo:
    def __init__(self, ids):
        self.ids = list(ids)

    def find_all(self):
        return [SimpleNamespace(id=value) for value in self.ids]


class _BrandRepo:
    def __init__(self, by_workspace):
        self.by_workspace = by_workspace
        self.queries: list[str] = []
        self.global_read = False

    def find_by_workspace(self, workspace_id):
        self.queries.append(workspace_id)
        return list(self.by_workspace.get(workspace_id, []))

    def list_workspace_ids(self):
        return list(self.by_workspace)

    def find_all(self):
        self.global_read = True
        raise AssertionError("tenant discovery must not use a global brand read")


# ── 1. Universal discovery is allowlist-free and is not authority ────────────


def test_all_active_brands_across_workspaces_are_discovered_without_allowlist(
    monkeypatch,
):
    # A retired rollout list that names none of the real brands must be inert.
    monkeypatch.setenv(LEGACY_BRAND_ALLOWLIST_ENV, "brand-legacy-pilot")
    repo = _BrandRepo({
        "workspace-a": [
            _brand("brand-gospel-2027", "workspace-a"),
            _brand("brand-paused", "workspace-a", status=BrandStatus.PAUSED),
        ],
        "workspace-b": [_brand("brand-db-audit", "workspace-b")],
        "workspace-c": [
            _brand("brand-new-unlisted", "workspace-c"),
            # A cross-tenant row returned by a buggy repository must be dropped.
            _brand("brand-leak", "workspace-b"),
        ],
    })

    workspace_ids = resolve_workspace_ids(
        repo, _WorkspaceRepo(["workspace-a", "workspace-b", "workspace-c"]),
    )
    brands, active_ids = discover_workspace_brands(repo, workspace_ids)

    assert repo.global_read is False
    assert sorted(active_ids) == [
        "brand-db-audit", "brand-gospel-2027", "brand-new-unlisted",
    ]
    assert "brand-leak" not in active_ids
    assert "brand-paused" not in active_ids


def test_every_discovered_active_brand_is_route_eligible_but_never_authorised(
    monkeypatch,
):
    monkeypatch.delenv(LEGACY_BRAND_ALLOWLIST_ENV, raising=False)
    repo = _BrandRepo({
        "workspace-a": [_brand("brand-gospel-2027", "workspace-a")],
        "workspace-b": [_brand("brand-db-audit", "workspace-b")],
        "workspace-c": [_brand("brand-new-unlisted", "workspace-c")],
    })
    workspace_ids = resolve_workspace_ids(repo, _WorkspaceRepo(list(repo.by_workspace)))
    brands, _ = discover_workspace_brands(repo, workspace_ids)

    for offset, brand in enumerate(brands):
        decision = evaluate_brand_content_eligibility(
            brand, workspace_id=brand.workspace_id, entry_point="test",
        )
        assert decision.eligible is True, brand.id
        assert decision.reason_code == "active_brand_in_workspace"
        # Eligibility is routing telemetry, never publishing authority.
        assert decision.publishing_authority is False
        assert decision.as_event_payload()["publishing_authority"] is False

        request = build_scheduled_mission_request(
            workspace_id=brand.workspace_id,
            brand_id=brand.id,
            automation_job_id=f"job-row-{offset}",
            job_id=f"pub-{offset}",
            automation_job_idempotency_key=f"{brand.id}-2026-12-24-{7 + offset:02d}-content",
            slot_date="2026-12-24",
            slot_hour=7 + offset,
            timezone_name="Africa/Blantyre",
            platform="facebook",
            source="scheduled",
        )
        validated = validate_scheduled_mission_request(request)
        assert validated["governance"] == {
            "advisory_only": True,
            "mission_admission_required": True,
            "external_actions_authorized": False,
            "publishing_must_use_existing_action_kernel": True,
        }


def test_manual_hold_does_not_block_a_due_scheduled_slot(monkeypatch):
    """The operator-visible 'queued manual jobs remain held' line is manual-only."""
    monkeypatch.delenv(
        "KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_ENABLED", raising=False,
    )
    now_hour = datetime.now(timezone.utc).hour
    scheduler = BrandScheduler.__new__(BrandScheduler)
    scheduler.brand = _brand("brand-a", "workspace-a")
    scheduler.ai_profile = SimpleNamespace(name="profile")
    scheduler._job_service = Mock()
    scheduler.timezone = timezone.utc
    scheduler.content_hours = [now_hour]
    scheduler.news_hours = []
    scheduler.max_posts_per_day = 5
    scheduler._fired_slots = set()
    scheduler._pipeline_status = {}
    scheduler._trigger_workflow = Mock(return_value=True)
    scheduler._trigger_news = Mock()

    # Manual legacy jobs stay held and the job queue is never read.
    assert scheduler._process_queued_manual_jobs() == 0
    scheduler._job_service.find_by_brand.assert_not_called()

    # A due scheduled slot still delegates to the shared Director route.
    scheduler._check_schedule()
    scheduler._trigger_workflow.assert_called_once()
    args, _kwargs = scheduler._trigger_workflow.call_args
    assert args[0] == "scheduled"


# ── 2. Director workload dispatch gates ──────────────────────────────────────


class _BrandQuery:
    def __init__(self, result, *, fail=False):
        self.filters = {}
        self._result = result
        self._fail = fail

    def select(self, _fields):
        return self

    def eq(self, key, value):
        self.filters[key] = value
        return self

    def limit(self, _count):
        return self

    def execute(self):
        if self._fail:
            raise RuntimeError("brand lookup unavailable")
        if self.filters == {"id": self._result["id"],
                            "workspace_id": self._result["workspace_id"]}:
            return SimpleNamespace(data=[dict(self._result)])
        return SimpleNamespace(data=[])


class _Supabase:
    def __init__(self, brand_row=None, *, fail=False):
        self._brand_row = brand_row or {}
        self._fail = fail

    def table(self, name):
        assert name == "brands"
        return _BrandQuery(self._brand_row, fail=self._fail)


class _FakeAdmissionStore:
    def __init__(self, _supabase):
        self.result = {
            "decision": "auto_admit",
            "persisted": True,
            "mission_id": "mission-a",
            "task_ids": ["task-kb", "task-draft"],
        }

    async def admit_if_pre_authorised(self, **_kwargs):
        return dict(self.result)


def _proposal(*, trigger_source="scheduled", brand_id="brand-a", include_kb=True):
    tasks = []
    candidates = []
    if include_kb:
        tasks.append({
            "task_id": "task-kb", "depends_on": [],
            "engine_id": _KB_RETRIEVE[0], "capability": _KB_RETRIEVE[1],
        })
        candidates.append({
            "agent_id": "agent-kb", "task_id": "task-kb",
            "engine_id": _KB_RETRIEVE[0], "capability": _KB_RETRIEVE[1],
            "role": "Researcher", "priority": 10, "estimated_tokens": 400,
        })
    tasks.append({
        "task_id": "task-draft",
        "depends_on": ["task-kb"] if include_kb else [],
        "engine_id": _DRAFT[0], "capability": _DRAFT[1],
    })
    candidates.append({
        "agent_id": "agent-draft", "task_id": "task-draft",
        "engine_id": _DRAFT[0], "capability": _DRAFT[1],
        "role": "Drafter", "priority": 8, "estimated_tokens": 400,
    })
    return {
        "proposal_id": "proposal-a",
        "request_id": "request-a",
        "correlation_id": "correlation-a",
        "trigger_source": trigger_source,
        "brand_id": brand_id,
        "tasks": tasks,
        "swarm_preview": {"complexity_score": 0.3, "candidates": candidates},
    }


def _install_dispatch(monkeypatch, *, enabled=True, brand_row=None, fail=False):
    from services import director_workload_identity_client as client_module
    from services.director import workspace_mission_admission_store as admission_module

    dispatch_calls = []

    class FakeClient:
        def dispatch_mission(self, **kwargs):
            dispatch_calls.append(kwargs)
            return {"status": "dispatched", "worker_waves": [{"status": "completed"}]}

    class FakeManager:
        client = FakeClient()

        def ensure_session(self):
            return None

    monkeypatch.setattr(admission_module, "WorkspaceMissionAdmissionStore",
                        _FakeAdmissionStore)
    monkeypatch.setattr(
        client_module, "get_director_workload_session_manager",
        lambda *, workspace_id: FakeManager(),
    )
    if enabled:
        monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "true")
    else:
        monkeypatch.delenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", raising=False)
    return ScheduledMissionProposalProcessor(
        director_store=SimpleNamespace(),
        supabase_client=_Supabase(brand_row, fail=fail),
    ), dispatch_calls


_ACTIVE_BRAND = {
    "id": "brand-a", "workspace_id": "workspace-a",
    "name": "Brand A", "slug": "brand-a", "status": "active",
}


@pytest.mark.asyncio
async def test_dispatch_requires_the_global_flag(monkeypatch):
    processor, calls = _install_dispatch(monkeypatch, enabled=False)
    assert await processor._dispatch_admitted_mission(
        workspace_id="workspace-a", mission_id="mission-a",
        task_ids=["task-kb", "task-draft"], proposal=_proposal(),
    ) is True
    assert calls == []


@pytest.mark.asyncio
async def test_dispatch_requires_policy_admission(monkeypatch):
    processor, calls = _install_dispatch(monkeypatch, brand_row=_ACTIVE_BRAND)
    processor_admission = _FakeAdmissionStore(None)
    processor_admission.result = {
        "decision": "review_required", "persisted": False,
    }
    from services.director import workspace_mission_admission_store as admission_module
    monkeypatch.setattr(
        admission_module, "WorkspaceMissionAdmissionStore",
        lambda _supabase: processor_admission,
    )
    assert await processor._try_auto_admit_proposal(
        workspace_id="workspace-a", proposal=_proposal(),
        action_type="scheduled_content_research",
    ) is True
    assert calls == []


@pytest.mark.asyncio
async def test_dispatch_requires_active_brand_in_requested_workspace(monkeypatch):
    paused = {**_ACTIVE_BRAND, "status": "paused"}
    processor, calls = _install_dispatch(monkeypatch, brand_row=paused)
    assert await processor._dispatch_admitted_mission(
        workspace_id="workspace-a", mission_id="mission-a",
        task_ids=["task-kb", "task-draft"], proposal=_proposal(),
    ) is True
    assert calls == []


@pytest.mark.asyncio
async def test_dispatch_never_uses_a_brand_from_another_workspace(monkeypatch):
    processor, calls = _install_dispatch(monkeypatch, brand_row=_ACTIVE_BRAND)
    assert await processor._dispatch_admitted_mission(
        workspace_id="workspace-other", mission_id="mission-a",
        task_ids=["task-kb", "task-draft"], proposal=_proposal(),
    ) is True
    assert calls == []


@pytest.mark.asyncio
async def test_dispatch_is_retryable_when_brand_lookup_fails(monkeypatch):
    processor, calls = _install_dispatch(monkeypatch, fail=True)
    assert await processor._dispatch_admitted_mission(
        workspace_id="workspace-a", mission_id="mission-a",
        task_ids=["task-kb", "task-draft"], proposal=_proposal(),
    ) is False
    assert calls == []


@pytest.mark.asyncio
async def test_scheduled_kb_mission_requests_the_governed_publish_handoff(monkeypatch):
    processor, calls = _install_dispatch(monkeypatch, brand_row=_ACTIVE_BRAND)
    assert await processor._try_auto_admit_proposal(
        workspace_id="workspace-a", proposal=_proposal(),
        action_type="scheduled_content_research",
    ) is True
    assert len(calls) == 1
    assert calls[0]["publish_handoff"] is True


@pytest.mark.asyncio
async def test_scheduled_mission_without_kb_path_does_not_request_publish(monkeypatch):
    processor, calls = _install_dispatch(monkeypatch, brand_row=_ACTIVE_BRAND)
    proposal = _proposal(include_kb=False)
    assert await processor._dispatch_admitted_mission(
        workspace_id="workspace-a", mission_id="mission-a",
        task_ids=["task-draft"], proposal=proposal,
    ) is True
    assert len(calls) == 1
    assert "publish_handoff" not in calls[0]


# ── 3. Governed handoff only after confirmed finalization ────────────────────


def _seed_b64() -> str:
    raw = Ed25519PrivateKey.generate().private_bytes(
        Encoding.Raw, PrivateFormat.Raw, NoEncryption(),
    )
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _client() -> DirectorWorkloadClient:
    return DirectorWorkloadClient(
        origin="https://kdo.example", workspace_id="workspace-a",
        agent_id="director-agent-a", private_key_b64=_seed_b64(),
    )


def _drive(client, *, wave_response, finalize_response, calls):
    def fake_authorized_post(path, _body):
        if path.endswith("/swarm/assess"):
            calls.append("assess")
            return {"spawned_agents": ["agent-a"],
                    "agents": {"agent-a": {"task_id": "task-a"}}}
        if path.endswith("/worker-wave"):
            calls.append("worker-wave")
            return wave_response
        if path.endswith("/advisory/finalize"):
            calls.append("finalize")
            return finalize_response
        raise AssertionError(path)

    def fake_handoff(*, mission_id, correlation_id):
        calls.append("publish-handoff")
        return {"status": "queued_for_publication", "mission_id": mission_id}

    client._authorized_post = fake_authorized_post
    client.handoff_publish = fake_handoff
    return client.dispatch_mission(
        mission_id="mission-a", task_ids=["task-a"], correlation_id="corr-a",
        request_id="request-a", task_dependencies={"task-a": []},
        candidate_assignments=[{
            "agent_id": "agent-a", "task_id": "task-a",
            "engine_id": _DRAFT[0], "capability": _DRAFT[1],
            "role": "Drafter", "priority": 1, "estimated_tokens": 100,
        }],
        publish_handoff=True,
    )


def test_handoff_is_queued_only_after_a_confirmed_finalization():
    calls: list[str] = []
    result = _drive(
        _client(),
        wave_response={"status": "completed", "results": [{"status": "completed"}]},
        finalize_response={"status": "partial", "authority": "none",
                           "publishing_authority_granted": False,
                           "external_actions_permitted": False},
        calls=calls,
    )
    assert calls[-2:] == ["finalize", "publish-handoff"]
    receipt = result["publish_handoff"]
    assert receipt["status"] == "queued_for_publication"
    assert receipt["publication_queued"] is True
    # A queued outbox row is never external-action authority.
    assert receipt["external_actions_permitted"] is False
    assert result["external_actions_permitted"] is False


def test_handoff_is_blocked_when_finalization_is_not_confirmed():
    calls: list[str] = []
    result = _drive(
        _client(),
        wave_response={"status": "completed", "results": [{"status": "completed"}]},
        finalize_response={"status": "held", "authority": "none"},
        calls=calls,
    )
    assert "publish-handoff" not in calls
    receipt = result["publish_handoff"]
    assert receipt["status"] == "blocked"
    assert receipt["reason"] == "mission_finalization_receipt_invalid"
    assert receipt["publication_queued"] is False


def test_handoff_is_blocked_when_finalization_claims_publishing_authority():
    calls: list[str] = []
    result = _drive(
        _client(),
        wave_response={"status": "completed", "results": [{"status": "completed"}]},
        finalize_response={"status": "partial",
                           "publishing_authority_granted": True},
        calls=calls,
    )
    assert "publish-handoff" not in calls
    receipt = result["publish_handoff"]
    assert receipt["status"] == "blocked"
    assert receipt["external_actions_permitted"] is False


def test_uncertain_wave_blocks_finalization_and_handoff():
    calls: list[str] = []
    result = _drive(
        _client(),
        wave_response={"status": "outcome_unknown", "results": []},
        finalize_response={"status": "partial"},
        calls=calls,
    )
    assert "finalize" not in calls
    assert "publish-handoff" not in calls
    receipt = result["publish_handoff"]
    assert receipt["status"] == "blocked"
    assert receipt["reason"] == (
        "mission_finalization_blocked_uncertain_worker_wave"
    )
    assert result["status"] == "reconciliation_required"
    assert result["reconciliation"]["automatic_retry_permitted"] is False
