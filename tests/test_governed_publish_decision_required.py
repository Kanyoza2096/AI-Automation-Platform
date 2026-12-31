"""The governed publish boundary never mints authority from job metadata.

``services/publish_worker.py`` used to be a second entry point into
``execute_governed_publish``. Nothing imported it (it was unreachable from every
entrypoint), so it has been retired. The invariants its tests guarded are
asserted here against the live boundary instead, so retiring the wrapper does
not retire the guarantee:

* a missing decision is refused before any action kernel exists;
* a job's ``source`` (scheduled/manual/director) is metadata, never a decision.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from core.decision_gate import DecisionGateError
from services.publish_orchestration import execute_governed_publish


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["scheduled", "manual", "director", "unknown"])
async def test_governed_publish_refuses_without_a_decision(source):
    with patch("services.action_kernel.build_default_action_kernel") as kernel:
        with pytest.raises(DecisionGateError):
            await execute_governed_publish(
                workspace_id="ws-safe",
                brand_id="brand-safe",
                platform="facebook",
                topic="topic",
                caption="caption",
                source=source,
                decision_id=None,
            )
    kernel.assert_not_called()


@pytest.mark.asyncio
async def test_governed_publish_refuses_an_empty_decision_id():
    with patch("services.action_kernel.build_default_action_kernel") as kernel:
        with pytest.raises(DecisionGateError):
            await execute_governed_publish(
                workspace_id="ws-safe",
                brand_id="brand-safe",
                platform="facebook",
                caption="caption",
                source="scheduled",
                decision_id="",
            )
    kernel.assert_not_called()
