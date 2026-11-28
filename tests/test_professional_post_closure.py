import asyncio
from types import SimpleNamespace

import pytest

from workflows.post_workflow import ValidateContentStep, _caption_ends_with_question


@pytest.mark.parametrize(
    "caption",
    [
        "What would you choose?",
        "A useful takeaway. What would you choose?",
        "A useful takeaway? #KDO #Technology",
        'A useful takeaway?")',
        "A useful takeaway?**",
    ],
)
def test_question_final_sentence_is_detected(caption):
    assert _caption_ends_with_question(caption) is True


@pytest.mark.parametrize(
    "caption",
    [
        "A useful takeaway.",
        "A useful takeaway! #KDO #Technology",
        "A useful takeaway? Earlier in the post. The final point is clear.",
        "A useful takeaway. #KDO",
    ],
)
def test_non_question_closure_is_not_rejected(caption):
    assert _caption_ends_with_question(caption) is False


def test_validate_content_blocks_question_ending_before_other_review():
    class Validator:
        calls = 0

        async def validate(self, **kwargs):
            self.calls += 1
            return SimpleNamespace(
                is_approved=True,
                status=SimpleNamespace(value="approved"),
                error_messages=[],
            )

    validator = Validator()
    step = ValidateContentStep(validator=validator, semantic_reviewer=object())
    with pytest.raises(Exception, match="professional non-question closing"):
        asyncio.run(step.async_run({
            "caption": "A useful post. What would you choose?",
            "topic": "Editorial standards",
            "brand": SimpleNamespace(name="Test Brand"),
            "content_result": {},
        }))
    assert validator.calls == 0
