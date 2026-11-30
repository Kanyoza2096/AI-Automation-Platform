import asyncio
from types import SimpleNamespace

import pytest

from workflows.post_workflow import ValidateContentStep


def test_validate_content_step_fails_closed_when_policy_validator_is_missing():
    step = ValidateContentStep(validator=None, semantic_reviewer=None)
    with pytest.raises(Exception, match="policy validator is unavailable"):
        asyncio.run(step.async_run({
            "caption": "A post without a verified evidence source.",
            "topic": "Example topic",
            "content_result": {},
        }))


def test_missing_semantic_reviewer_is_advisory_when_policy_and_evidence_pass(monkeypatch):
    import services.content_evidence as evidence

    monkeypatch.setattr(evidence, "validate_editorial_specificity", lambda caption: (True, "ok"))
    monkeypatch.setattr(evidence, "validate_caption_evidence", lambda caption, sources: (True, "ok", []))

    class Validator:
        async def validate(self, **kwargs):
            return SimpleNamespace(
                is_approved=True, is_rejected=False,
                status=SimpleNamespace(value="approved"),
                error_messages=[], warnings_count=0,
                to_dict=lambda: {"status": "approved", "approved": True},
            )

    result = asyncio.run(ValidateContentStep(validator=Validator(), semantic_reviewer=None).async_run({
        "caption": "A post that states a concept without numeric claims.",
        "topic": "Example topic",
        "content_result": {},
    }))
    assert result["approved"] is True
    assert result["semantic_review"]["reviewer_available"] is False
