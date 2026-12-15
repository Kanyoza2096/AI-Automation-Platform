"""Regression guards: the retired Reliability Engine must stay unmounted."""

from pathlib import Path

import pytest

from services.reliability.engine import (
    RELIABILITY_ENGINE_ENABLED,
    ReliabilityEngine,
    init_reliability_engine,
)


def test_reliability_engine_is_hard_disabled():
    assert RELIABILITY_ENGINE_ENABLED is False


@pytest.mark.asyncio
async def test_engine_cannot_be_started():
    engine = ReliabilityEngine()
    with pytest.raises(RuntimeError, match="disabled"):
        await engine.start()
    assert engine.health_check()["status"] == "stopped"


@pytest.mark.asyncio
async def test_engine_cannot_be_initialized():
    with pytest.raises(RuntimeError, match="disabled"):
        await init_reliability_engine()


def test_runtime_integrations_do_not_import_or_handoff_to_reliability_engine():
    root = Path(__file__).resolve().parents[1]
    autonomous_loop = (root / "core" / "autonomous_loop.py").read_text()
    circulation_monitor = (root / "core" / "circulation_monitor.py").read_text()

    assert "services.reliability" not in autonomous_loop
    assert "init_reliability_engine" not in autonomous_loop
    assert "services.reliability" not in circulation_monitor
    assert "_handoff_reliability" not in circulation_monitor
