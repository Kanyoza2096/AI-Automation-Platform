import asyncio
import re
from types import SimpleNamespace


def test_autonomous_routing_includes_publish_command():
    from core.autonomous_loop import AutonomousLoop
    src = open("core/autonomous_loop.py", encoding="utf-8").read()
    assert '"publish_command": self._handle_publish_command' in src


def test_post_workflow_uses_actual_source_and_scheduled_caption():
    from workflows.post_workflow import GenerateContentStep  # noqa: F401
    # Structural contract: the scheduled caption override is read, the real
    # source is forwarded, and the scheduled post id reaches the publish call.
    src = open("workflows/post_workflow.py", encoding="utf-8").read()
    assert 'context.get("scheduled_caption")' in src
    assert 'source=source' in src
    assert 'scheduled_post_id = context.get("scheduled_post_id")' in src
    assert 'scheduled_post_id=scheduled_post_id' in src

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

    # The public post route left api/v1.py when the v1 surface was split into
    # routers; the contract is unchanged: the route calls the governed wrapper,
    # the wrapper delegates to the canonical pipeline that owns the decision
    # check, and the workflow never calls the raw publish helper.
    api = Path("api/routers/posts.py").read_text()
    orchestration = Path("services/publish_orchestration.py").read_text()
    workflow = Path("workflows/post_workflow.py").read_text()
    assert "from services.publish_orchestration import run_publish" in api
    assert "run_publish(" in api
    assert "return await run_canonical_publish(" in orchestration
    assert "execute_governed_publish(" in workflow
    assert "run_publish(" not in workflow


def test_empty_generation_fails_without_content_review_checkers():
    from pathlib import Path
    source = Path("workflows/post_workflow.py").read_text(encoding="utf-8")
    assert "if not caption_to_check.strip():" in source
    assert re.search(r"content review checkers .* by operator", source)
    assert 'result.get("error_code") or "EMPTY_GENERATION"' in source

def test_media_generation_failure_remains_a_technical_block():
    from pathlib import Path
    source = Path("workflows/post_workflow.py").read_text(encoding="utf-8")
    assert 'if result.get("publishable") is False:' in source
    assert '"CONTENT_NOT_PUBLISHABLE"' in source
    # A failed render is a technical step failure with its own code, not a
    # content verdict; the caption evidence gate is a separate, later check.
    assert "media_artifact.has_failed" in source
    assert 'code="publish_media_render_failed"' in source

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
