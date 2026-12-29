"""Contract tests for the dedicated automation process.

Three things must stay true, because each of them was false before:

1. A dedicated process runs the governed Action Outbox drainer, and the topology
   registry records where it is hosted. ``services/action_outbox_worker`` documents
   that the web process must never import it, so without that process nothing
   drains ``action_outbox`` in production. The honcho manifest itself stays
   web-only (512 MiB budget), so the drainer is hosted externally and that host
   is declared, not assumed.
2. That process is slim: it must not boot infrastructure, or the publish outbox
   drainer, SLO monitor, sector reconcilers and event consumers would each run
   twice.
3. It fails closed: no durable database means no execution.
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


# ── deployment manifest ────────────────────────────────────────────────────────


def test_manifest_stays_web_only():
    """RAM policy from #971: honcho launches the web process and nothing else."""
    commands = _procfile_commands()
    assert list(commands) == ["web"], commands
    assert "automation_worker" not in commands["web"]


def test_automation_host_is_declared_in_the_topology_registry():
    from services import scheduler_registry as registry

    hosted = {name: reason for name, reason in registry.EXTERNAL_HOSTS.items()}
    for loop in ("action_outbox", "business_automation"):
        assert "workers.automation_worker" in hosted[loop], hosted[loop]


def test_automation_launcher_does_not_serve_http():
    source = AUTOMATION_SOURCE.read_text()
    assert "gunicorn" not in source
    assert "kdo_process_launcher" not in source


# ── slim startup contract (static) ────────────────────────────────────────────

FORBIDDEN_IMPORTS = ("lifecycle", "workers.runtime", "services.kdo_process_launcher")
FORBIDDEN_USAGE = ("boot_infrastructure", "run_service")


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


# ── fail-closed ───────────────────────────────────────────────────────────────


def test_run_refuses_to_start_without_a_durable_database(monkeypatch):
    import workers.automation_worker as aw

    monkeypatch.setattr("workers.action_outbox.resolve_db", lambda: None)
    with pytest.raises(RuntimeError, match="durable action outbox database is required"):
        asyncio.run(aw.run(db=None, install_signal_handlers=False))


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

    async def __call__(self, stop_event, interval_seconds=5.0):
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
    await asyncio.sleep(0)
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


# ── shutdown behaviour ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_dead_loop_takes_the_process_down(monkeypatch):
    """A drainer that dies must not leave business automations running alone."""
    import workers.automation_worker as aw

    monkeypatch.setenv("KDO_AUTOMATION_BUSINESS_LOOP_ENABLED", "1")

    class _DyingWorker:
        async def run(self, stop_event):
            raise RuntimeError("lease ownership lost")

    class _LongRunner:
        async def __call__(self, stop_event, interval_seconds=5.0):
            await stop_event.wait()
            await asyncio.sleep(3600)

    monkeypatch.setattr(aw, "build_tasks", lambda stop, db=None, **kw: _real_build(aw, stop, db))
    monkeypatch.setattr(aw, "_env_float", lambda name, default: 0.5)

    async def _real_build(module, stop, db):
        tasks = [
            asyncio.create_task(module._heartbeat_loop(stop), name="automation-heartbeat"),
            asyncio.create_task(_DyingWorker().run(stop), name="action-outbox-drainer"),
            asyncio.create_task(_LongRunner()(stop), name="business-automation"),
        ]
        return tasks

    # The process must return promptly instead of waiting for SIGTERM.
    await asyncio.wait_for(aw.run(db=object(), install_signal_handlers=False), timeout=5)


@pytest.mark.asyncio
async def test_drain_cancels_loops_that_outlive_the_budget():
    import workers.automation_worker as aw

    async def _stubborn():
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            raise

    task = asyncio.create_task(_stubborn(), name="stubborn")
    await asyncio.sleep(0)
    await aw._drain([task], 0.05)
    assert task.cancelled()


def test_heartbeat_file_is_separate_from_the_single_loop_launcher():
    import workers.action_outbox as single
    import workers.automation_worker as multi

    assert multi.HEARTBEAT_FILE != single.HEARTBEAT_FILE
