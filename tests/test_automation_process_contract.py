"""Contract tests for the automation process (one service, two processes).

The approved topology is: the existing KDO service runs ``web`` plus exactly one
slim ``automation`` process under the same honcho supervisor and memory limit.

What these tests defend:

1. The manifest launches exactly those two processes, and the automation process
   is the governed drainer module, never an HTTP server.
2. The process is slim: it never boots infrastructure, so the publish outbox
   drainer, SLO monitor, sector reconcilers and event consumers are not started
   twice.
3. A failing loop or an unconfigured database degrades the process and is
   reported through health evidence. It never exits, because honcho terminates
   every child when one exits and that would take the web app down.
4. The worker consumes governed work only: it admits no missions, holds no
   Director role and has no publishing authority of its own.
"""
import asyncio
import pathlib
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
AUTOMATION_SOURCE = ROOT / "workers/automation_worker.py"
SINGLE_LOOP_SOURCE = ROOT / "workers/action_outbox.py"
PROCFILE = ROOT / "Procfile"


def _procfile_commands() -> dict:
    commands = {}
    for line in PROCFILE.read_text().splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        name, command = stripped.split(":", 1)
        commands[name.strip()] = command.strip()
    return commands


# ── deployment manifest ───────────────────────────────────────────────────────


def test_manifest_launches_web_and_one_automation_process():
    commands = _procfile_commands()
    assert list(commands) == ["web", "automation"], commands
    assert "workers.automation_worker" in commands["automation"]
    assert "automation_worker" not in commands["web"]


def test_automation_launcher_does_not_serve_http():
    command = _procfile_commands()["automation"]
    assert "gunicorn" not in command
    assert "kdo_process_launcher" not in command
    source = AUTOMATION_SOURCE.read_text()
    assert "gunicorn" not in source
    assert "kdo_process_launcher" not in source


def test_automation_loops_are_manifest_owned_not_external():
    from services import scheduler_registry as registry

    assert registry.PROCFILE_OWNER_MAP.get("automation") == registry.OWNER_AUTOMATION
    assert "action_outbox" not in registry.EXTERNAL_HOSTS
    assert "business_automation" not in registry.EXTERNAL_HOSTS
    owners = registry.declared_owners(PROCFILE.read_text())
    assert {registry.OWNER_WEB, registry.OWNER_AUTOMATION} <= owners


# ── slim startup contract (static) ────────────────────────────────────────────

FORBIDDEN_IMPORTS = ("lifecycle", "workers.runtime", "services.kdo_process_launcher")
FORBIDDEN_USAGE = ("boot_infrastructure", "run_service")
FORBIDDEN_AUTHORITY = (
    "services.director",
    "publish_handoff",
    "admit_mission",
    "admission",
)


def _imported_modules(path: pathlib.Path) -> set[str]:
    import ast

    modules = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
            modules.update(f"{node.module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
    return modules


def _used_identifiers(path: pathlib.Path) -> set[str]:
    import ast

    names = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            names.add(node.func.id)
    return names


@pytest.mark.parametrize("source", [AUTOMATION_SOURCE, SINGLE_LOOP_SOURCE], ids=["automation", "single_loop"])
def test_slim_modules_never_boot_infrastructure(source):
    """Static check on the import graph, not on prose: both modules explain in
    their docstrings why they skip infrastructure, so text search is useless."""
    imported = _imported_modules(source)
    offenders = {module for module in imported if module in FORBIDDEN_IMPORTS}
    assert offenders == set(), f"{source.name} imports infrastructure: {sorted(offenders)}"
    used = _used_identifiers(source) & set(FORBIDDEN_USAGE)
    assert used == set(), f"{source.name} calls infrastructure boot: {sorted(used)}"


def test_automation_process_holds_no_authority_of_its_own():
    text = AUTOMATION_SOURCE.read_text()
    offenders = [token for token in FORBIDDEN_AUTHORITY if token in text]
    assert offenders == [], f"automation worker references authority surfaces: {offenders}"
    imported = _imported_modules(AUTOMATION_SOURCE)
    assert not {m for m in imported if m.startswith("services.director")}, sorted(imported)


def test_web_boot_modules_never_import_the_drainer():
    for name in ("main.py", "lifecycle.py"):
        text = (ROOT / name).read_text()
        for token in ("action_outbox_worker", "workers.action_outbox", "workers.automation_worker"):
            assert token not in text, f"{name} must not import {token}"


# ── slim startup contract (runtime) ───────────────────────────────────────────


def test_importing_the_automation_process_pulls_in_no_web_stack():
    """A fresh interpreter proves the import graph, not just the source text."""
    code = (
        "import sys, workers.automation_worker\n"
        "heavy = [m for m in ('lifecycle', 'main', 'fastapi', 'gunicorn', 'workers.runtime') if m in sys.modules]\n"
        "print(','.join(heavy))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=120,
        env={"PYTHONPATH": str(ROOT), "PATH": "/usr/bin:/bin:/usr/local/bin"},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "", f"unexpected heavy imports: {result.stdout.strip()}"


def test_heavy_dependencies_stay_lazy():
    """Action Kernel and the recovery modules must not load before they are needed."""
    code = (
        "import sys, workers.automation_worker\n"
        "heavy = [m for m in ("
        "'services.action_kernel', 'services.v67_recovery_lifecycle',"
        "'services.autonomous_exception_recovery', 'services.business_automation',"
        "'core.publish_outbox') if m in sys.modules]\n"
        "print(','.join(heavy))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=120,
        env={"PYTHONPATH": str(ROOT), "PATH": "/usr/bin:/bin:/usr/local/bin"},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "", f"eagerly imported: {result.stdout.strip()}"


# ── supervision: never exit, always report ────────────────────────────────────


def test_missing_database_degrades_instead_of_exiting(monkeypatch, tmp_path):
    import workers.automation_worker as aw

    monkeypatch.setattr(aw, "DB_RETRY_SECONDS", 0.05)
    monkeypatch.setattr(aw, "HEALTH_FILE", tmp_path / "health.json")
    monkeypatch.setattr("workers.action_outbox.resolve_db", lambda: None)

    async def _scenario():
        stop = asyncio.Event()
        state = aw._State()
        task = asyncio.create_task(aw._outbox_loop(None, stop, state))
        await asyncio.sleep(0.2)
        assert not task.done(), "the loop must keep running instead of exiting"
        assert state.status == "degraded"
        assert state.error == "database_unconfigured"
        stop.set()
        await asyncio.wait_for(task, timeout=2)

    asyncio.run(_scenario())


def test_a_dead_loop_is_restarted_and_the_process_survives(monkeypatch):
    import workers.automation_worker as aw

    monkeypatch.setattr(aw, "RESTART_BACKOFF_SECONDS", 0.01)
    monkeypatch.setattr(aw, "MAX_RESTART_BACKOFF_SECONDS", 0.02)
    calls = {"n": 0}

    async def _crash():
        calls["n"] += 1
        raise RuntimeError("lease ownership lost")

    async def _scenario():
        stop = asyncio.Event()
        state = aw._State()
        task = asyncio.create_task(aw._supervise("action-outbox-drainer", _crash, stop, state))
        await asyncio.sleep(0.2)
        assert not task.done(), "supervisor must not exit; honcho would stop the web process"
        assert calls["n"] >= 2, calls
        assert state.status == "degraded"
        assert (state.error or "").startswith("action-outbox-drainer_crashed")
        stop.set()
        await asyncio.wait_for(task, timeout=2)
        assert task.done()

    asyncio.run(_scenario())


def test_supervisor_returns_promptly_once_stopping_is_set():
    import workers.automation_worker as aw

    async def _scenario():
        stop = asyncio.Event()
        state = aw._State()
        started = asyncio.Event()

        async def _long():
            started.set()
            await stop.wait()

        task = asyncio.create_task(aw._supervise("action-outbox-drainer", _long, stop, state))
        await asyncio.wait_for(started.wait(), timeout=2)
        stop.set()
        await asyncio.wait_for(task, timeout=2)

    asyncio.run(_scenario())


# ── composition ───────────────────────────────────────────────────────────────


class _RecordingWorker:
    def __init__(self):
        self.started = False

    async def run(self, stop_event):
        self.started = True
        await stop_event.wait()


class _RecordingBusinessRunner:
    def __init__(self):
        self.started = False
        self.interval = None

    async def __call__(self, stop_event, interval_seconds=30.0):
        self.started = True
        self.interval = interval_seconds
        await stop_event.wait()


async def _compose(monkeypatch, *, enabled: bool, interval: str | None = None):
    import workers.automation_worker as aw

    monkeypatch.setenv("KDO_AUTOMATION_BUSINESS_LOOP_ENABLED", "1" if enabled else "0")
    if interval is not None:
        monkeypatch.setenv("KDO_BUSINESS_AUTOMATION_INTERVAL_SECONDS", interval)
    stop = asyncio.Event()
    worker = _RecordingWorker()
    business = _RecordingBusinessRunner()
    tasks = await aw.build_tasks(stop, db=object(), outbox_worker=worker, business_runner=business)
    await asyncio.sleep(0.05)
    return aw, stop, worker, business, tasks


@pytest.mark.asyncio
async def test_drainer_always_runs(monkeypatch):
    aw, stop, worker, business, tasks = await _compose(monkeypatch, enabled=False)
    try:
        assert worker.started is True
        assert business.started is False
        names = [task.get_name() for task in tasks]
        assert names == ["automation-heartbeat", "action-outbox-drainer"]
    finally:
        stop.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_business_loop_joins_the_same_process_and_shares_the_stop_event(monkeypatch):
    aw, stop, worker, business, tasks = await _compose(monkeypatch, enabled=True, interval="7")
    try:
        assert worker.started is True
        assert business.started is True
        assert business.interval == 7.0
        assert [task.get_name() for task in tasks] == [
            "automation-heartbeat",
            "action-outbox-drainer",
            "business-automation",
        ]
        stop.set()
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=5)
        for task in tasks:
            assert task.done() and not task.cancelled()
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_drain_cancels_loops_that_outlive_the_budget():
    import workers.automation_worker as aw

    async def _stubborn():
        await asyncio.sleep(30)

    task = asyncio.create_task(_stubborn(), name="stubborn")
    await asyncio.sleep(0.01)
    await aw._drain([task], 0.05)
    assert task.cancelled()


# ── health evidence ───────────────────────────────────────────────────────────


def test_heartbeat_path_is_the_one_readiness_reads_with_a_distinct_mode(monkeypatch):
    monkeypatch.delenv("KDO_ACTION_OUTBOX_HEARTBEAT_FILE", raising=False)
    monkeypatch.delenv("KDO_AUTOMATION_HEALTH_EVIDENCE_FILE", raising=False)
    import importlib

    import workers.action_outbox as single
    import workers.automation_worker as multi

    multi = importlib.reload(multi)
    from services.operational_readiness import default_worker_specs

    assert multi.HEARTBEAT_FILE == single.HEARTBEAT_FILE
    assert multi.MODE == "automation"
    spec = [s for s in default_worker_specs({}) if s.worker_id == "action-outbox"][0]
    assert spec.heartbeat_path == str(multi.HEARTBEAT_FILE)
    assert spec.health_evidence_path == str(multi.HEALTH_FILE)
    assert set(spec.expected_modes) == {"action-outbox", "automation"}


def test_health_evidence_reports_degraded_with_a_reason(monkeypatch, tmp_path):
    import workers.automation_worker as aw
    from services.worker_health_evidence import read_health_evidence

    target = tmp_path / "health.json"
    monkeypatch.setattr(aw, "HEALTH_FILE", target)
    state = aw._State()
    state.set("degraded", "action-outbox-drainer_crashed:RuntimeError")
    aw._write_health(state)

    evidence = read_health_evidence(target, expected_worker_id="action-outbox")
    assert evidence.status.value == "ok", evidence.reason
    assert evidence.reported_status == "degraded"
    assert evidence.worker_id == "action-outbox"
    assert evidence.mode == "automation"

def test_state_changes_reach_health_evidence_without_waiting_for_the_heartbeat(monkeypatch, tmp_path):
    """A degraded worker must not look `starting` for a whole heartbeat interval."""
    import workers.automation_worker as aw
    from services.worker_health_evidence import read_health_evidence

    target = tmp_path / "health.json"
    monkeypatch.setattr(aw, "HEALTH_FILE", target)
    monkeypatch.setattr(aw, "HEARTBEAT_FILE", tmp_path / "hb.json")

    async def _scenario():
        stop = asyncio.Event()
        state = aw._State()
        task = asyncio.create_task(aw._evidence_loop(stop, state))
        await asyncio.sleep(0.2)
        state.set("degraded", "database_unconfigured")
        for _ in range(40):
            evidence = read_health_evidence(target, expected_worker_id="action-outbox")
            if evidence.reported_status == "degraded":
                break
            await asyncio.sleep(0.05)
        stop.set()
        await asyncio.wait_for(task, timeout=2)
        assert evidence.reported_status == "degraded", evidence.reported_status

    asyncio.run(_scenario())
