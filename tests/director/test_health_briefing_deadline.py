"""Regression tests for Director health briefing provider deadlines."""
from __future__ import annotations

import asyncio
import importlib.util
import logging
from pathlib import Path

# Load the focused module directly: importing services.director executes its
# broad public __init__ surface and pulls unrelated runtime dependencies.
_MODULE_PATH = Path(__file__).resolve().parents[2] / "services" / "director" / "health_briefing.py"
_SPEC = importlib.util.spec_from_file_location("director_health_briefing_under_test", _MODULE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)
generate_health_briefing = _MODULE.generate_health_briefing


class _Result:
    ok = True
    data = {
        "executive_assessment": "All observed services are healthy.",
        "incidents": [],
        "trends": [],
        "limitations": [],
    }
    provider = "test-provider"
    model = "test-model"
    latency_ms = 50
    reason = None
    finish_reason = "stop"
    attempted = ["test-provider:test-model"]


class _SlowGateway:
    async def complete_async_structured(self, *args, **kwargs):
        await asyncio.sleep(0.04)
        return _Result()

class _UnavailableGateway:
    async def complete_async_structured(self, *args, **kwargs):
        raise RuntimeError("simulated provider unavailability")

class _CapturingGateway:
    def __init__(self):
        self.prompt = ""

    async def complete_async_structured(self, prompt, **kwargs):
        self.prompt = prompt
        return _Result()


def test_briefing_timeout_shields_provider_task_and_observes_late_result(caplog, monkeypatch):
    # Production enforces a five-second minimum. Shorten only the wait in
    # this isolated unit test so the timeout path is deterministic and fast.
    original_wait_for = asyncio.wait_for

    async def short_wait_for(awaitable, timeout):
        return await original_wait_for(awaitable, timeout=0.005)

    monkeypatch.setattr(_MODULE.asyncio, "wait_for", short_wait_for)

    async def run():
        brief = await generate_health_briefing(
            {"api": "ok"},
            gateway=_SlowGateway(),
            timeout_seconds=5.0,
        )
        # The caller receives a deterministic fallback at its own deadline.
        assert brief["mode"] == "deterministic_fallback"
        # The shielded provider task is allowed to finish and its metadata is
        # consumed by the late-result callback rather than silently discarded.
        await asyncio.sleep(0.06)
        return brief

    with caplog.at_level(logging.WARNING, logger="kanyoza.director.health_briefing"):
        asyncio.run(run())

    assert "completed after caller deadline" in caplog.text
    assert "test-provider" in caplog.text
    assert "test-model" in caplog.text


def test_fallback_describes_available_job_status_counts_truthfully():
    async def run():
        return await generate_health_briefing(
            {"api": "ok"},
            diagnostics={
                "job_stats_service": {
                    "status_counts": {"DELEGATED": 9},
                    "active_jobs": 0,
                }
            },
            gateway=_UnavailableGateway(),
        )

    brief = asyncio.run(run())
    assert brief["mode"] == "deterministic_fallback"
    assert any("Job status counts were supplied" in item for item in brief["limitations"])
    assert not any("records and queue backlog were not supplied" in item for item in brief["limitations"])


def test_prompt_uses_available_job_status_evidence():
    gateway = _CapturingGateway()

    brief = asyncio.run(
        generate_health_briefing(
            {"api": "ok"},
            diagnostics={
                "job_stats_service": {
                    "status_counts": {"DELEGATED": 9},
                    "active_jobs": 0,
                }
            },
            gateway=gateway,
        )
    )

    assert brief["mode"] == "llm"
    assert "If job status_counts are supplied" in gateway.prompt
    assert "Historical comparison is unavailable" in gateway.prompt
    assert "job database failure records are unavailable" not in gateway.prompt
