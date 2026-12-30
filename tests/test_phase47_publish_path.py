import asyncio
from types import SimpleNamespace


def test_autonomous_routing_includes_publish_command():
    from core.autonomous_loop import AutonomousLoop
    src = open("core/autonomous_loop.py", encoding="utf-8").read()
    assert '"publish_command": self._handle_publish_command' in src


def test_post_workflow_uses_actual_source_and_scheduled_caption():
    from workflows.post_workflow import GenerateContentStep
    # Structural contract: the implementation must expose the scheduled override.
    src = open("workflows/post_workflow.py", encoding="utf-8").read()
    assert 'context.get("scheduled_caption")' in src
    assert 'source=source' in src
    assert 'scheduled_post_id=context.get("scheduled_post_id")' in src

def test_outbox_has_scheduled_reconciler():
    src = open("core/publish_outbox.py", encoding="utf-8").read()
    assert "def _finalize_scheduled_post" in src
    assert '"published"' in src
    assert '"uncertain"' in src


def test_content_publish_surface_has_no_direct_provider_publish_bypass():
    """Content-facing orchestration must enter the governed publish boundary."""
    from pathlib import Path

    surfaces = {
        "services/v70_6_content_marketing_operating_loop.py": Path("services/v70_6_content_marketing_operating_loop.py").read_text(),
        "workflows/post_workflow.py": Path("workflows/post_workflow.py").read_text(),
        "api/v1.py": Path("api/v1.py").read_text(),
    }
    forbidden = (
        "PublishOutbox(",
        ".publish_all(",
        "facebook.post_to_page(",
        "twitter.post(",
        "linkedin.post(",
    )
    for name, text in surfaces.items():
        assert not any(token in text for token in forbidden), f"publish bypass in {name}"


def test_public_post_and_workflow_enter_governed_publish_boundary():
    from pathlib import Path

    api = Path("api/v1.py").read_text()
    workflow = Path("workflows/post_workflow.py").read_text()
    assert "run_publish(" in api
    assert "execute_governed_publish(" in workflow
    assert "run_publish(" not in workflow


def test_empty_generation_fails_without_content_review_checkers():
    from pathlib import Path
    source = Path("workflows/post_workflow.py").read_text(encoding="utf-8")
    assert "if not caption_to_check.strip():" in source
    assert "content review checkers are disabled by operator decision" in source
    assert 'result.get("error_code") or "EMPTY_GENERATION"' in source

def test_media_generation_failure_remains_a_technical_block():
    from pathlib import Path
    source = Path("workflows/post_workflow.py").read_text(encoding="utf-8")
    assert 'if result.get("publishable") is False:' in source
    assert '"CONTENT_NOT_PUBLISHABLE"' in source
    assert "validate_caption_evidence(" not in source

def test_empty_generated_caption_is_retryable_not_a_validation_rejection():
    from pathlib import Path
    from scheduler.brand_scheduler import _workflow_failure_is_retryable

    source = Path("workflows/post_workflow.py").read_text(encoding="utf-8")
    assert 'code="ai_generation_unavailable"' in source
    failure_evidence = {
        "failed_steps": [{
            "step": "generate_content",
            "error_code": "ai_generation_unavailable",
            "error": "Content generation returned an empty caption",
        }]
    }
    assert _workflow_failure_is_retryable(failure_evidence) is True
