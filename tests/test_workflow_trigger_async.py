"""Regression tests for async workflow-trigger dispatch."""

import ast
from pathlib import Path


def test_workflow_trigger_uses_selected_content_route_and_manager():
    """Routine mode uses BrandScheduler; Director mode keeps durable mission intake."""

    source_path = (
        Path(__file__).resolve().parents[1]
        / "api"
        / "routers"
        / "workflows.py"
    )
    module = ast.parse(source_path.read_text(encoding="utf-8"))

    workflow_trigger = next(
        node
        for node in module.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "workflow_trigger"
    )
    calls = [
        node
        for node in ast.walk(workflow_trigger)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "trigger_for_brand"
    ]
    names = {
        node.id for node in ast.walk(workflow_trigger) if isinstance(node, ast.Name)
    }

    assert len(calls) == 1
    assert "BrandSchedulerManager" in names
    assert "content_publishing_route" in names
    assert "director" in {
        node.value for node in ast.walk(workflow_trigger)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }


def test_director_manual_trigger_enqueues_without_inline_proposal_processing():
    """Manual Director triggers must return after durable enqueue, not wait for planning."""
    source_path = (
        Path(__file__).resolve().parents[1]
        / "api"
        / "routers"
        / "workflows.py"
    )
    module = ast.parse(source_path.read_text(encoding="utf-8"))
    workflow_trigger = next(
        node for node in module.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "workflow_trigger"
    )
    names = {
        node.id for node in ast.walk(workflow_trigger) if isinstance(node, ast.Name)
    }
    attributes = {
        node.attr for node in ast.walk(workflow_trigger) if isinstance(node, ast.Attribute)
    }

    assert "ScheduledMissionProposalProcessor" not in names
    assert "publish_event" in attributes
    assert "event_id" in names
    status_code_keywords = {
        keyword.arg
        for node in ast.walk(workflow_trigger)
        if isinstance(node, ast.Call)
        for keyword in node.keywords
    }
    assert "status_code" in status_code_keywords
    assert "proposal_ready" not in {
        node.value for node in ast.walk(workflow_trigger)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
