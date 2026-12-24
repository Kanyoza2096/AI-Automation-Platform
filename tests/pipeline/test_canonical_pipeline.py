from __future__ import annotations
import pytest
from unittest.mock import patch, MagicMock


@pytest.mark.asyncio
async def test_orchestration_delegates_to_canonical():
    from services.publish_orchestration import run_publish
    with patch("domain.publishing.canonical_pipeline.run_canonical_publish") as inner:
        async def _fake(**kw):
            return {"ok": True, "dry_run": True, "delegated": True}
        inner.side_effect = _fake
        result = await run_publish(workspace_id="ws", dry_run=True)
    assert result.get("delegated") is True


@pytest.mark.asyncio
async def test_pipeline_stage_order():
    from domain.publishing.canonical_pipeline import run_canonical_publish
    with patch("core.publish_authorization.assert_publish_allowed") as gate:
        decision = MagicMock(); decision.decision_id = "dec-order"
        gate.return_value = decision
        result = await run_canonical_publish(workspace_id="ws", dry_run=True)
    stages = [s["stage"] for s in result["trace"]]
    assert stages.index("content") < stages.index("guardian")
    assert stages.index("guardian") < stages.index("metabolism")
    assert stages.index("metabolism") < stages.index("council")
    assert stages.index("council") < stages.index("director")


def _async_result(value):
    async def _inner(*_args, **_kwargs):
        return value
    return _inner


async def _run_with_council(council_status, *, source, risk_level):
    from domain.publishing import canonical_pipeline as cp
    with patch("core.publish_authorization.assert_publish_allowed") as gate, \
         patch.object(cp, "_council_deliberate",
                      new=_async_result({"status": council_status, "reason": "policy"})), \
         patch.object(cp, "_guardian_evaluate",
                      new=_async_result({"status": "allow"})), \
         patch.object(cp, "_metabolism_check",
                      new=_async_result({"status": "ok"})):
        gate.return_value = MagicMock(decision_id="dec-council")
        return await cp.run_canonical_publish(
            workspace_id="ws", source=source, risk_level=risk_level, dry_run=True
        )


@pytest.mark.asyncio
async def test_required_council_veto_blocks_publish():
    result = await _run_with_council("veto", source="director", risk_level="medium")
    assert result["ok"] is False
    assert result["code"] == "council_veto"


@pytest.mark.asyncio
async def test_required_council_revision_demand_blocks_publish():
    result = await _run_with_council(
        "needs_revision", source="director", risk_level="high"
    )
    assert result["ok"] is False
    assert result["code"] == "council_veto"


@pytest.mark.asyncio
async def test_council_veto_stays_advisory_for_authorized_source():
    # Manual/api sources skip Council entirely, so a veto status cannot arise;
    # the enforcement must not change behaviour on that path.
    result = await _run_with_council("veto", source="manual", risk_level="medium")
    assert result.get("code") != "council_veto"

