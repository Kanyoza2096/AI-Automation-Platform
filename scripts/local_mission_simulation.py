#!/usr/bin/env python3
"""Local end-to-end mission simulation for KDO (non-publishing).

Runs three real stages against the local stack and writes a machine-readable
report:

1. Scheduler -> Director admission. The real
   ``evaluate_scheduled_mission_admission`` / ``build_workspace_mission_plan``
   compose a mission from a scheduled proposal. Asserted: admission does not
   grant execution or external-action authority.
2. Director -> governed publish connector boundary. The real
   ``domain.publishing.canonical_pipeline._connector_execute`` (execution-managed
   path) invokes the local non-delivering sink and classifies the receipt.
   Asserted: status ``succeeded`` with a synthetic ``local-sink-`` id and zero
   network calls.
3. Optional local database check. Reports which Director tables are present and
   never writes anything.

The wave (worker_loop) and the durable outbox require the Supabase-compatible
data plane; they are exercised by the repository's Director tests and by the
compose ``app`` service. This script never fakes their success.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services import local_environment_guard as guard  # noqa: E402
from services.local_publish_sink import build_local_sink_container  # noqa: E402

WORKSPACE_ID = "ws-local-sim"
BRAND_ID = "brand-local-sim"
PROPOSAL_ID = "prop-local-sim"
REQUEST_ID = "req-local-sim"


@dataclass
class Stage:
    name: str
    status: str  # passed | failed | skipped
    detail: dict = field(default_factory=dict)


@dataclass
class Report:
    environment: str
    stages: list[Stage] = field(default_factory=list)

    def add(self, stage: Stage) -> None:
        self.stages.append(stage)

    def to_dict(self) -> dict:
        return {
            "environment": self.environment,
            # This script runs independently validated stages, not one wired
            # end-to-end mission. The connected admission->wave->sink proof is
            # tests/test_local_stack_connected_simulation.py.
            "mode": "staged",
            "full_end_to_end": False,
            "stages_independently_validated": True,
            "connected_proof": "tests/test_local_stack_connected_simulation.py",
            "stages": [asdict(s) for s in self.stages],
            "ok": all(s.status in {"passed", "skipped"} for s in self.stages),
        }


def _policy() -> dict:
    return {
        "schema_version": "kdo.director.mission-admission-policy.v1",
        "enabled": True,
        "auto_admit_actions": ["scheduled_content_research"],
        "approval_modes": {"scheduled_content_research": "none", "content_publish": "dual"},
        "max_estimated_tokens": 6000,
        "max_tasks": 6,
        "allowed_specialists": [
            {"engine_id": "knowledge_base", "capability": "knowledge.retrieve_brand_material"},
            {"engine_id": "content_drafting", "capability": "content.draft_text"},
        ],
    }


def _proposal(trigger_source: str) -> dict:
    common = {
        "schema_version": "kdo.director.scheduled-content-mission-proposal.v1",
        "proposal_id": PROPOSAL_ID,
        "request_id": REQUEST_ID,
        "workspace_id": WORKSPACE_ID,
        "brand_id": BRAND_ID,
        "status": "review_required",
        "authority": "none",
        "advisory_only": True,
        "mission_admitted": False,
        "execution_started": False,
        "agents_spawned": False,
        "external_actions_authorized": False,
        "plan_summary": {"summary": "Draft one Knowledge-Base-grounded caption."},
        "trigger_source": trigger_source,
        "tasks": [
            {
                "task_id": "task-kb-retrieve",
                "title": "Retrieve brand material",
                "description": "Retrieve the brand Knowledge Base material.",
                "engine_id": "knowledge_base",
                "capability": "knowledge.retrieve_brand_material",
                "depends_on": [],
                "acceptance_criteria": ["Source excerpt recorded"],
                "estimated_tokens": 900,
                "allowed_specialists": [
                    {"engine_id": "knowledge_base", "capability": "knowledge.retrieve_brand_material"}
                ],
            },
            {
                "task_id": "task-draft-text",
                "title": "Draft the caption",
                "description": "Draft a text-only caption from the retrieved material.",
                "engine_id": "content_drafting",
                "capability": "content.draft_text",
                "depends_on": ["task-kb-retrieve"],
                "acceptance_criteria": ["One text-only caption"],
                "estimated_tokens": 900,
                "allowed_specialists": [
                    {"engine_id": "content_drafting", "capability": "content.draft_text"}
                ],
            },
        ],
    }
    if trigger_source == "scheduled":
        correlation = "corr-local-sim-scheduled"
        fingerprint = "a" * 64
        automation_key = "sched-local-1"
        common.update(
            {
                "correlation_id": correlation,
                "request_fingerprint": fingerprint,
                "scheduled_slot": {"date": "2026-12-24", "hour": 9, "timezone": "UTC"},
                "source_job": {
                    "source_type": "scheduled_automation_job",
                    "workspace_id": WORKSPACE_ID,
                    "brand_id": BRAND_ID,
                    "automation_job_id": "job-local-1",
                    "scheduler_job_id": "sched-local-1",
                    "automation_job_idempotency_key": automation_key,
                    "idempotency_key": f"scheduled-content:{automation_key}",
                    "request_id": REQUEST_ID,
                    "correlation_id": correlation,
                    "request_fingerprint": fingerprint,
                },
            }
        )
    else:  # manual
        common.update(
            {
                "correlation_id": "corr-local-sim-manual",
                "request_fingerprint": "b" * 64,
                "idempotency_key": f"manual-content:{REQUEST_ID}",
                "platform": "facebook",
            }
        )
    return common


def stage_admission(trigger_source: str) -> Stage:
    from services.director.scheduled_mission_admission import (
        build_workspace_mission_plan,
        evaluate_scheduled_mission_admission,
    )

    proposal = _proposal(trigger_source)
    decision = evaluate_scheduled_mission_admission(
        workspace_id=WORKSPACE_ID, proposal=proposal, policy=_policy()
    )
    plan = build_workspace_mission_plan(
        workspace_id=WORKSPACE_ID, proposal=proposal, admission_decision=decision
    )
    plan_decision = plan.get("admission_decision") or {}
    ok = (
        decision.get("decision") == "auto_admit"
        and decision.get("execution_authority_granted") is False
        and decision.get("external_action_authority_granted") is False
        and plan_decision.get("execution_authority_granted") is False
        and plan.get("external_actions_authorized") is False
        and plan.get("execution_started") is False
        and plan.get("agents_spawned") is False
    )
    return Stage(
        name=f"scheduler_to_director_admission[{trigger_source}][staged]",
        status="passed" if ok else "failed",
        detail={
            "decision": decision.get("decision"),
            "mission_id": plan.get("mission_id"),
            "task_count": len(plan.get("tasks", [])),
            "execution_authority_granted": plan_decision.get("execution_authority_granted"),
            "external_actions_authorized": plan.get("external_actions_authorized"),
        },
    )


async def stage_sink_publish() -> Stage:
    from domain.publishing.canonical_pipeline import _connector_execute

    container = build_local_sink_container()

    async def _publish() -> dict:
        return await _connector_execute(
            container=container,
            workspace_id=WORKSPACE_ID,
            # No brand: skip social-account resolution so no DB is required; the
            # point is the provider boundary, not account lookup.
            brand_id=None,
            platform="facebook",
            caption="A local, non-delivered draft caption.",
            topic="local simulation",
            decision_id="decision-local-sim",
            idempotency_key="sim:local-sink:1",
            allow_simulate=False,
            execution_managed=True,
        )

    first = await _publish()
    second = await _publish()
    sink = container.local_sink
    post_id = first.get("platform_post_id")
    ok = (
        first.get("status") == "succeeded"
        and isinstance(post_id, str)
        and post_id.startswith("local-sink-")
        # Must be labelled simulation, never a live production publication.
        and first.get("mode") == "local_sink"
        and first.get("simulated") is True
        and second.get("platform_post_id") == post_id  # idempotent per key
        and sink.network_calls == 0
        and len(sink.calls) == 2
    )
    return Stage(
        name="director_to_publish_connector_boundary[local_sink][staged]",
        status="passed" if ok else "failed",
        detail={
            "connector_status": first.get("status"),
            "platform_post_id": post_id,
            "mode": first.get("mode"),
            "simulated": first.get("simulated"),
            "is_real_publication": False,
            "idempotent_replay_same_id": second.get("platform_post_id") == post_id,
            "network_calls": sink.network_calls,
            "sink_calls": len(sink.calls),
        },
    )


def stage_database() -> Stage:
    dsn = os.environ.get("DATABASE_URL") or os.environ.get("SUPABASE_DB_URL")
    parts = guard.local_database_target(dsn)
    if parts is None:
        return Stage("local_database_profile[staged]", "skipped", {"reason": "no local DATABASE_URL"})
    try:
        import psycopg
    except Exception as exc:  # noqa: BLE001
        return Stage("local_database_profile[staged]", "skipped", {"reason": f"psycopg unavailable: {exc}"})
    try:
        with psycopg.connect(**{**parts, 'connect_timeout': 5}) as conn:
            present = {
                name: conn.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{name}",)).fetchone()[0]
                for name in ("director_missions", "director_tasks", "publish_outbox", "director_colony_claims")
            }
        return Stage("local_database_profile[staged]", "passed", {"tables_present": present, "dbname": parts["dbname"]})
    except Exception as exc:  # noqa: BLE001
        return Stage("local_database_profile[staged]", "failed", {"reason": str(exc).splitlines()[0][:200]})


async def _run(args: argparse.Namespace) -> int:
    guard.require_local_publish_sink(os.environ)
    report = Report(environment=(os.environ.get("ENVIRONMENT") or "unset"))

    for trigger in ("scheduled", "manual"):
        report.add(stage_admission(trigger))
    report.add(
        Stage(
            "connected_admission_wave_sink[not_run_here]",
            "skipped",
            {
                "reason": (
                    "the connected proof runs real run_spawned_wave in "
                    "tests/test_local_stack_connected_simulation.py"
                ),
                "durable_outbox_drain": "not run locally (needs full governed kernel tables)",
            },
        )
    )
    report.add(await stage_sink_publish())
    report.add(stage_database())

    out = Path(args.write_report)
    out.write_text(json.dumps(report.to_dict(), indent=2), encoding="utf-8")

    print("KDO local mission simulation")
    print("=" * 60)
    for stage in report.stages:
        print(f"[{stage.status:7}] {stage.name}")
        for key, value in stage.detail.items():
            print(f"            {key}: {value}")
    print(f"\nreport: {out}")
    print(f"overall: {'OK' if report.to_dict()['ok'] else 'FAILED'}")
    return 0 if report.to_dict()["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write-report",
        default=str(Path(os.environ.get("TMPDIR", "/tmp")) / "kdo_local_simulation_report.json"),
    )
    args = parser.parse_args(argv)
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
