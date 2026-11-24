import asyncio

import pytest

from workflows.post_workflow import ValidateContentStep


def test_validate_content_step_fails_closed_when_reviewer_is_missing():
    step = ValidateContentStep(validator=object(), semantic_reviewer=None)
    with pytest.raises(Exception, match="semantic reviewer is unavailable"):
        asyncio.run(step.async_run({
            "caption": "A post without a verified evidence source.",
            "topic": "Example topic",
            "content_result": {},
        }))
