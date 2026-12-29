"""Single inventory of KDO background loops and the process that owns each one.

Before this module there was no way to answer "is the scheduler running?".
Loops are started from four unrelated boot sites: ``main.py`` lifespan,
``lifecycle.boot_infrastructure``, ``workers/runtime.run_service`` and the
Director's own start method. Nothing enumerated them, so a loop that no process
started looked identical to one that was healthy.

This module is a declaration, not a runner. It changes no behaviour; it makes the
topology assertable, so a loop silently losing its process is a test failure.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

OWNER_WEB = "web"
OWNER_AUTOMATION = "automation"
OWNER_WORKERS = "workers"
OWNER_ENGINEERING = "engineering-worker"


@dataclass(frozen=True)
class SchedulerLoop:
    name: str
    owner: str
    started_by: str
    start_symbol: str
    flag: Optional[str] = None
    purpose: str = ""


SECTOR_RECONCILERS = (
    ("it", "build_it_reconciliation_scheduler"),
    ("it_service_remediation", "build_it_service_remediation_reconciliation_scheduler"),
    ("manufacturing_maintenance", "build_manufacturing_maintenance_reconciliation_scheduler"),
    ("finance", "build_finance_reconciliation_scheduler"),
    ("crm_message", "build_crm_message_reconciliation_scheduler"),
    ("education_parent_message", "build_education_parent_message_reconciliation_scheduler"),
    ("healthcare_patient_message", "build_healthcare_patient_message_reconciliation_scheduler"),
    ("commerce_order_notification", "build_commerce_order_notification_reconciliation_scheduler"),
)

_WEB_LOOPS = (
    SchedulerLoop("knowledge_review_sweep", OWNER_WEB, "main.py", "start_knowledge_review_sweep_scheduler",
                  flag="KDO_KB_REVIEW_SWEEP_INTERVAL_SECONDS", purpose="knowledge evidence review"),
    SchedulerLoop("failed_job_sweep", OWNER_WEB, "main.py", "start_failed_job_sweep_scheduler",
                  purpose="recover safe stale and abandoned jobs"),
    SchedulerLoop("system_testing_scheduler", OWNER_WEB, "main.py", "start_system_testing_scheduler",
                  flag="KDO_SYSTEM_TESTING_SCHEDULER_ENABLED", purpose="system-testing runs"),
    SchedulerLoop("publish_outbox_drainer", OWNER_WEB, "lifecycle.py", "publish_outbox.start_drainer",
                  purpose="durable publish outbox drain"),
    SchedulerLoop("slo_alerter", OWNER_WEB, "lifecycle.py", "slo_alerter.start_monitor",
                  purpose="SLO breach alerting"),
    SchedulerLoop("engagement_tracker", OWNER_WEB, "lifecycle.py", "start_engagement_tracking",
                  purpose="engagement capture for learning labels"),
    SchedulerLoop("organism_event_bridge", OWNER_WEB, "lifecycle.py", "organism_event_bridge.start_shared",
                  purpose="shared organism event bus"),
    SchedulerLoop("plugin_registry", OWNER_WEB, "lifecycle.py", "registry.start_all",
                  purpose="plugin lifecycle"),
    SchedulerLoop("director_main_loop", OWNER_WEB, "services/director/core.py", "_main_loop",
                  flag="KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", purpose="mission dispatch cycle"),
    SchedulerLoop("director_event_drain_loop", OWNER_WEB, "services/director/core.py", "_event_drain_loop",
                  purpose="mission event drain"),
    # The single-leader lease loop is declared by PR #973 (feat/director-leadership-election)
    # and joins this registry once that branch merges.
) + tuple(
    SchedulerLoop(f"{sector}_reconciliation", OWNER_WEB, "lifecycle.py", symbol,
                  purpose=f"{sector} reconciliation")
    for sector, symbol in SECTOR_RECONCILERS
)

# Governed action dispatch and scheduled business automations run in the dedicated
# `automation` Procfile process (workers.automation_worker), which is slim: it does
# not boot infrastructure. The compose-only `workers` topology keeps its own
# heartbeat loop, which is a liveness artifact of that topology rather than a
# capability, so it stays under OWNER_WORKERS.
_AUTOMATION_LOOPS = (
    SchedulerLoop("action_outbox", OWNER_AUTOMATION, "workers/automation_worker.py", "action-outbox-drainer",
                  purpose="governed action outbox drain"),
    SchedulerLoop("business_automation", OWNER_AUTOMATION, "workers/automation_worker.py", "business-automation",
                  flag="KDO_AUTOMATION_BUSINESS_LOOP_ENABLED", purpose="due scheduled business automations"),
    SchedulerLoop("automation_heartbeat", OWNER_AUTOMATION, "workers/automation_worker.py", "_heartbeat_loop",
                  purpose="process liveness heartbeat"),
)

_WORKERS_LOOPS = (
    SchedulerLoop("workers_heartbeat", OWNER_WORKERS, "workers/runtime.py", "_heartbeat_loop",
                  purpose="compose-topology liveness heartbeat"),
)

_ENGINEERING_LOOPS = (
    SchedulerLoop("engineering_worker", OWNER_ENGINEERING, "services/kdo_process_launcher.py",
                  "kdo_engineering_worker_process", flag="KDO_ENGINEERING_WORKER_ENABLED",
                  purpose="engineering vertical execution"),
)

SCHEDULER_LOOPS: tuple[SchedulerLoop, ...] = (
    _WEB_LOOPS + _AUTOMATION_LOOPS + _WORKERS_LOOPS + _ENGINEERING_LOOPS
)

# Procfile process name -> registry owner. The honcho manifest launches only the
# web process (512 MiB service budget, asserted by
# tests/test_verification_in_process_integration.py); every other loop must name
# its real host in EXTERNAL_HOSTS rather than be silently assumed to run.
PROCFILE_OWNER_MAP = {"web": OWNER_WEB}

# loop name -> where it actually runs when the manifest does not launch it.
EXTERNAL_HOSTS = {
    "workers_heartbeat": "compose topology only (deploy/local docker-compose)",
    "engineering_worker": "external engineering worker; flag-gated, removed from honcho",
    "action_outbox": "external automation process: python -m workers.automation_worker",
    "business_automation": "external automation process: python -m workers.automation_worker",
    "automation_heartbeat": "external automation process: python -m workers.automation_worker",
}


def loops_for_owner(owner: str) -> tuple[SchedulerLoop, ...]:
    return tuple(loop for loop in SCHEDULER_LOOPS if loop.owner == owner)


def declared_owners(procfile_text: str) -> frozenset[str]:
    """Owners started by a Procfile, derived from its process names."""
    owners = set()
    for line in procfile_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        process_name = stripped.split(":", 1)[0].strip()
        owner = PROCFILE_OWNER_MAP.get(process_name)
        if owner:
            owners.add(owner)
    return frozenset(owners)


def undeclared_loops(procfile_text: str) -> tuple[SchedulerLoop, ...]:
    """Loops whose owning process the deployment manifest does not start."""
    owners = declared_owners(procfile_text)
    return tuple(loop for loop in SCHEDULER_LOOPS if loop.owner not in owners)


def unhosted_loops(procfile_text: str) -> tuple[SchedulerLoop, ...]:
    """Loops with neither a manifest process nor a documented external host."""
    return tuple(
        loop for loop in undeclared_loops(procfile_text)
        if loop.name not in EXTERNAL_HOSTS
    )


def describe(procfile_text: str = "") -> dict:
    """Machine-readable topology report; never starts or stops anything."""
    owners = declared_owners(procfile_text) if procfile_text else frozenset()
    return {
        "total_loops": len(SCHEDULER_LOOPS),
        "owners": sorted({loop.owner for loop in SCHEDULER_LOOPS}),
        "declared_owners": sorted(owners),
        "by_owner": {owner: len(loops_for_owner(owner)) for owner in sorted({l.owner for l in SCHEDULER_LOOPS})},
        "undeclared": [loop.name for loop in undeclared_loops(procfile_text)] if procfile_text else [],
        "unhosted": [loop.name for loop in unhosted_loops(procfile_text)] if procfile_text else [],
        "external_hosts": dict(EXTERNAL_HOSTS),
    }
