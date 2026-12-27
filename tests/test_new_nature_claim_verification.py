"""Regression tests for the New Nature claim-to-source gate.

These reproduce the production failure patterns without any credentials:
  * Mark 10:33-40 misquoting "handed over to us" and citing vv35-41 / 10:45
  * Galatians 2:9-16 reversing who confronted whom
  * empty supporting source ids passing an advisory review
  * a disabled checker passing vacuously
  * a repair that introduces a new unsupported claim
"""
import asyncio
from types import SimpleNamespace

import pytest

from services.new_nature_claim_verification import (
    build_scripture_truth,
    extract_citations,
    extract_quotations,
    verify_new_nature_claims,
)


# ── Fixtures ────────────────────────────────────────────────────────────────

_MARK_10 = {
    33: "Behold, we are going up to Jerusalem. The Son of Man will be delivered "
        "to the chief priests and the scribes. They will condemn him to death, "
        "and will deliver him to the Gentiles.",
    34: "They will mock him, spit on him, scourge him, and kill him. After three "
        "days he will rise again.",
    35: "James and John, the sons of Zebedee, came near to him, saying, Teacher, "
        "we want you to do for us whatever we ask.",
    36: "He said to them, What do you want me to do for you?",
    37: "They said to him, Grant to us that we may sit, one at your right hand, "
        "and one at your left hand, in your glory.",
    38: "But Jesus said to them, You don't know what you are asking.",
    39: "They said to him, We are able. Jesus said to them, You shall indeed "
        "drink the cup that I drink.",
    40: "but to sit at my right hand and at my left hand is not mine to give.",
}

_GALATIANS_2 = {
    9: "and when they perceived the grace that was given to me, James and Cephas "
       "and John, they who were reputed to be pillars, gave to me and Barnabas the "
       "right hand of fellowship, that we should go to the Gentiles, and they to "
       "the circumcision.",
    10: "They only asked us to remember the poor, which indeed I was also eager to do.",
    11: "But when Cephas came to Antioch, I resisted him to his face, because he "
        "stood condemned.",
    12: "For before some people came from James, he ate with the Gentiles. But "
        "when they came, he drew back and separated himself, fearing those who "
        "were of the circumcision.",
    13: "And the rest of the Jews joined him in his hypocrisy, so that even "
        "Barnabas was carried away with their hypocrisy.",
    14: "But when I saw that they didn't walk uprightly according to the truth of "
        "the Good News, I said to Cephas before them all, If you, being a Jew, "
        "live as the Gentiles do, and not as the Jews do, why do you compel the "
        "Gentiles to live as the Jews do?",
    15: "We, being Jews by nature, and not Gentile sinners,",
    16: "yet knowing that a man is not justified by the works of the law but "
        "through faith in Jesus Christ, even we believed in Christ Jesus, that we "
        "might be justified by faith in Christ, and not by the works of the law, "
        "because no flesh will be justified by the works of the law.",
}


def _evidence(book: str, chapter: int, texts: dict[int, str], code: str) -> list[dict]:
    return [
        {
            "source_id": f"ebible:{code}:{chapter}:{verse}",
            "text": text,
            "metadata": {"scripture_reference": f"{book} {chapter}:{verse}"},
        }
        for verse, text in texts.items()
    ]


def _mark_evidence() -> list[dict]:
    return _evidence("Mark", 10, _MARK_10, "MRK")


def _galatians_evidence() -> list[dict]:
    return _evidence("Galatians", 2, _GALATIANS_2, "GAL")


def _truth(evidence: list[dict]):
    truth = build_scripture_truth(evidence)
    assert truth is not None
    return truth


class FakeVerifier:
    def __init__(self, claims):
        self.claims = claims
        self.calls = 0

    async def verify(self, **_kwargs):
        self.calls += 1
        return {"claims": self.claims, "rationale": "test verifier"}


def _supported_mark_claims() -> list[dict]:
    return [
        {
            "claim": "Jesus said the Son of Man would be delivered to the chief priests and scribes",
            "kind": "fact",
            "support_status": "supported",
            "source_ids": ["ebible:MRK:10:33"],
            "evidence_span": "will be delivered to the chief priests and the scribes",
        },
        {
            "claim": "He would be condemned to death",
            "kind": "fact",
            "support_status": "supported",
            "source_ids": ["ebible:MRK:10:33"],
            "evidence_span": "They will condemn him to death",
        },
        {
            "claim": "He would rise after three days",
            "kind": "fact",
            "support_status": "supported",
            "source_ids": ["ebible:MRK:10:34"],
            "evidence_span": "After three days he will rise again",
        },
        {
            "claim": "Ambition can creep into discipleship",
            "kind": "interpretation",
            "support_status": "not_applicable",
            "source_ids": [],
            "evidence_span": "",
        },
    ]


# ── Deterministic reference extraction ──────────────────────────────────────

def test_canonical_out_of_range_reference_is_unresolved():
    truth = _truth(_mark_evidence())
    findings = extract_citations(
        "Mark 10:33-40 records the prediction, and Mark 10:45 explains service.",
        truth,
    )
    by_raw = {finding.raw: finding for finding in findings}
    assert by_raw["Mark 10:33-40"].resolved is True
    assert by_raw["Mark 10:45"].resolved is False


def test_bare_vv_reference_out_of_range_is_unresolved():
    truth = _truth(_mark_evidence())
    findings = extract_citations(
        "Mark 10:33-40 teaches this; the first will be last, as vv35-41 shows.",
        truth,
    )
    bare = [finding for finding in findings if finding.kind == "bare_verse"]
    assert bare and bare[0].resolved is False
    assert bare[0].normalized == "Mark 10:35-41"


def test_abbreviated_reference_resolves_or_rejects():
    truth = _truth(_mark_evidence())
    in_range = extract_citations("Mk 10:33-40 records it.", truth)
    assert in_range and in_range[0].resolved is True
    assert in_range[0].normalized == "Mark 10:33-40"

    out_of_range = extract_citations("Gal 2:16 says something else.", truth)
    assert out_of_range and out_of_range[0].resolved is False
    assert out_of_range[0].normalized == "Galatians 2:16"


def test_bare_chapter_verse_out_of_range_with_book_context():
    truth = _truth(_mark_evidence())
    findings = extract_citations(
        "Mark 10:33-40 says this, yet 11:5 does not.",
        truth,
    )
    bare = [finding for finding in findings if finding.kind == "bare_chapter_verse"]
    assert bare and bare[0].normalized == "Mark 11:5"
    assert bare[0].resolved is False


@pytest.mark.parametrize(
    "caption",
    [
        "Join us at 7:00 and 9:30 for worship, then read Mark 10:33-40.",
        "Service times 9:00 and 11:30. Mark 10:33-40 is today's reading.",
        "Available from 8:00 to 5:00. Mark 10:33-40 is the passage.",
    ],
)
def test_clock_times_are_not_treated_as_scripture_references(caption):
    truth = _truth(_mark_evidence())
    findings = extract_citations(caption, truth)
    kinds = {finding.kind for finding in findings}
    assert "bare_chapter_verse" not in kinds
    assert all(finding.raw == "Mark 10:33-40" for finding in findings)


# ── Deterministic quotation checks ──────────────────────────────────────────

def test_fabricated_quotation_is_detected():
    truth = _truth(_mark_evidence())
    findings = extract_quotations(
        'Mark 10:33-40 says the Son of Man was "handed over to us".',
        truth,
    )
    assert len(findings) == 1
    assert findings[0].found_in_passage is False
    assert findings[0].labelled_paraphrase is False


def test_verbatim_quotation_is_accepted():
    truth = _truth(_mark_evidence())
    findings = extract_quotations(
        'The text says "delivered to the chief priests and the scribes".',
        truth,
    )
    assert len(findings) == 1
    assert findings[0].found_in_passage is True


def test_labelled_paraphrase_is_not_a_fabricated_quotation():
    truth = _truth(_mark_evidence())
    findings = extract_quotations(
        'Jesus, in other words, "would be betrayed into their hands".',
        truth,
    )
    assert len(findings) == 1
    assert findings[0].found_in_passage is False
    assert findings[0].labelled_paraphrase is True


# ── Full gate: production failure patterns ──────────────────────────────────

def test_mark_out_of_range_and_extra_material_blocks_publication():
    caption = (
        "Mark 10:33-40 records Jesus predicting his death. The first will be last, "
        "as vv35-41 shows. Mark 10:45 explains that the Son of Man came to serve."
    )
    result = asyncio.run(
        verify_new_nature_claims(caption, _mark_evidence(), verifier=FakeVerifier(_supported_mark_claims()))
    )
    assert result["ok"] is False
    assert result["status"] == "blocked"
    reasons = " ".join(result["reasons"])
    assert "reference_out_of_range" in reasons
    assert "vv35-41" in reasons
    assert "Mark 10:45" in reasons


def test_mark_fabricated_quote_blocks_even_with_supporting_claims():
    caption = (
        'Mark 10:33-40 records that the Son of Man was "handed over to us" and condemned.'
    )
    result = asyncio.run(
        verify_new_nature_claims(caption, _mark_evidence(), verifier=FakeVerifier(_supported_mark_claims()))
    )
    assert result["ok"] is False
    assert "fabricated_quotation" in " ".join(result["reasons"])


def test_galatians_wrong_actor_is_blocked_when_verifier_reports_unsupported():
    caption = (
        "Galatians 2:9-16 shows Peter and James confronting Paul about his ministry "
        "to the Gentiles."
    )
    claims = [
        {
            "claim": "Peter and James confronted Paul",
            "kind": "fact",
            "support_status": "unsupported",
            "source_ids": [],
            "evidence_span": "",
        }
    ]
    result = asyncio.run(
        verify_new_nature_claims(caption, _galatians_evidence(), verifier=FakeVerifier(claims))
    )
    assert result["ok"] is False
    assert "unsupported_claim" in " ".join(result["reasons"])


def test_galatians_wrong_actor_citing_a_verse_without_the_actor_is_blocked():
    caption = (
        "Galatians 2:9-16 shows Peter and James confronting Paul about his ministry "
        "to the Gentiles."
    )
    claims = [
        {
            "claim": "Peter and James confronted Paul",
            "kind": "fact",
            "support_status": "supported",
            "source_ids": ["ebible:GAL:2:11"],
            "evidence_span": "when Cephas came to Antioch, I resisted him to his face",
        }
    ]
    result = asyncio.run(
        verify_new_nature_claims(caption, _galatians_evidence(), verifier=FakeVerifier(claims))
    )
    assert result["ok"] is False
    assert "actor_not_in_support" in " ".join(result["reasons"])


def test_empty_support_ids_are_not_approved():
    caption = "Mark 10:33-40 records Jesus predicting his death."
    claims = [
        {
            "claim": "Jesus predicted his death",
            "kind": "fact",
            "support_status": "supported",
            "source_ids": [],
            "evidence_span": "",
        }
    ]
    result = asyncio.run(
        verify_new_nature_claims(caption, _mark_evidence(), verifier=FakeVerifier(claims))
    )
    assert result["ok"] is False
    assert result["supporting_source_ids"] == []
    assert "missing_support" in " ".join(result["reasons"])


def test_unresolved_support_id_is_not_approved():
    caption = "Mark 10:33-40 records Jesus predicting his death."
    claims = [
        {
            "claim": "Jesus predicted his death",
            "kind": "fact",
            "support_status": "supported",
            "source_ids": ["kb-not-this-passage"],
            "evidence_span": "They will condemn him to death",
        }
    ]
    result = asyncio.run(
        verify_new_nature_claims(caption, _mark_evidence(), verifier=FakeVerifier(claims))
    )
    assert result["ok"] is False
    assert "unresolved_support" in " ".join(result["reasons"])


def test_ungrounded_evidence_span_is_not_approved():
    caption = "Mark 10:33-40 records Jesus predicting his death."
    claims = [
        {
            "claim": "Jesus predicted his death",
            "kind": "fact",
            "support_status": "supported",
            "source_ids": ["ebible:MRK:10:33"],
            "evidence_span": "a sentence that is not in the verse",
        }
    ]
    result = asyncio.run(
        verify_new_nature_claims(caption, _mark_evidence(), verifier=FakeVerifier(claims))
    )
    assert result["ok"] is False
    assert "ungrounded_support" in " ".join(result["reasons"])


def test_disabled_checker_fails_closed():
    caption = "Mark 10:33-40 records Jesus predicting his death."
    result = asyncio.run(
        verify_new_nature_claims(caption, _mark_evidence(), verifier=None)
    )
    assert result["ok"] is False
    assert result["reason"] == "claim_verification_unavailable"
    assert result["verification_status"] == "quality_gate_only"
    assert result["grants_publish_authority"] is False


def test_valid_supported_caption_is_approved():
    caption = (
        "Mark 10:33-40 records Jesus telling the Twelve that the Son of Man would "
        "be delivered to the chief priests and scribes, condemned to death, and "
        "rise after three days. Their story shows how easily ambition creeps into "
        "discipleship. This passage invites us to weigh our own desire for status."
    )
    result = asyncio.run(
        verify_new_nature_claims(caption, _mark_evidence(), verifier=FakeVerifier(_supported_mark_claims()))
    )
    assert result["ok"] is True
    assert result["status"] == "verified"
    assert result["supporting_source_ids"]
    assert set(result["supporting_source_ids"]) <= set(result["retrieved_source_ids"])
    assert result["grants_publish_authority"] is False


def test_valid_interpretation_without_factual_claims_is_allowed():
    caption = "Mark 10:33-40 invites us to consider the cost of discipleship."
    claims = [
        {
            "claim": "Consider the cost of discipleship",
            "kind": "application",
            "support_status": "not_applicable",
            "source_ids": [],
            "evidence_span": "",
        }
    ]
    result = asyncio.run(
        verify_new_nature_claims(caption, _mark_evidence(), verifier=FakeVerifier(claims))
    )
    assert result["ok"] is True
    assert result["has_fact_claims"] is False
    assert result["supporting_source_ids"] == []


def test_range_evidence_row_is_a_grounded_unit():
    """Promoted KB rows may carry a verse range; it stays the source of truth."""
    evidence = [
        {
            "source_id": "kb-passage-range",
            "text": "Behold, we are going up to Jerusalem. After three days he will rise again.",
            "metadata": {"scripture_reference": "Mark 10:33-34"},
        }
    ]
    truth = build_scripture_truth(evidence)
    assert truth is not None
    from services.scripture_passage_evidence import normalize_scripture_reference

    assert truth.passage_reference == "Mark 10:33-34"
    assert normalize_scripture_reference("Mark 10:34") in truth.verse_keys
    findings = extract_citations("Mark 10:33-34 records it.", truth)
    assert findings and findings[0].resolved is True


def test_missing_retrieved_passage_fails_closed():
    result = asyncio.run(
        verify_new_nature_claims(
            "Mark 10:33-40 records it.", [], verifier=FakeVerifier(_supported_mark_claims())
        )
    )
    assert result["ok"] is False
    assert result["reason"] == "no_retrieved_passage"


# ── Workflow enforcement ────────────────────────────────────────────────────

def _new_nature_brand():
    return SimpleNamespace(
        id="brand-f762c6f893b1",
        workspace_id="ws-e6eb6528d5b9",
        name="New Nature in Christ Community",
        slug="new-nature-in-christ-community",
        style_category="bible_teaching",
    )


def _approved_policy_validator():
    return SimpleNamespace(
        is_approved=True,
        is_rejected=False,
        status=SimpleNamespace(value="approved"),
        error_messages=[],
        warnings_count=0,
        to_dict=lambda: {"status": "approved", "approved": True},
    )


def test_validate_content_step_blocks_new_nature_without_claim_gate(monkeypatch):
    import services.content_evidence as evidence
    from core.errors import AIValidationError
    from workflows.post_workflow import ValidateContentStep

    monkeypatch.setattr(evidence, "validate_editorial_specificity", lambda caption: (True, "ok"))

    class Validator:
        async def validate(self, **_kwargs):
            return _approved_policy_validator()

    class Reviewer:
        async def review(self, **_kwargs):
            return {
                "approved": True,
                "status": "advisory",
                "reason": "advisory",
                "claims": [],
                "supporting_source_ids": [],
                "scores": {},
                "rationale": "advisory",
                "improvements": [],
            }

    step = ValidateContentStep(
        validator=Validator(),
        semantic_reviewer=Reviewer(),
        claim_verifier=FakeVerifier([]),
    )
    context = {
        "caption": "Mark 10:33-40 records Jesus predicting his death.",
        "topic": "Mark 10:33-40",
        "brand": _new_nature_brand(),
        "content_result": {},
        "knowledge_evidence": _mark_evidence(),
    }
    with pytest.raises(AIValidationError, match="claim-to-source verification failed"):
        asyncio.run(step.async_run(context))


def test_validate_content_step_approves_new_nature_with_verified_claim(monkeypatch):
    import services.content_evidence as evidence
    from workflows.post_workflow import ValidateContentStep

    monkeypatch.setattr(evidence, "validate_editorial_specificity", lambda caption: (True, "ok"))

    class Validator:
        async def validate(self, **_kwargs):
            return _approved_policy_validator()

    class Reviewer:
        async def review(self, **_kwargs):
            return {
                "approved": True,
                "status": "advisory",
                "reason": "advisory",
                "claims": [],
                "supporting_source_ids": [],
                "scores": {},
                "rationale": "advisory",
                "improvements": [],
            }

    caption = (
        "Mark 10:33-40 records Jesus telling the Twelve that the Son of Man would "
        "be delivered to the chief priests and scribes and rise after three days. "
        "This passage invites us to weigh our own desire for status."
    )
    step = ValidateContentStep(
        validator=Validator(),
        semantic_reviewer=Reviewer(),
        claim_verifier=FakeVerifier(_supported_mark_claims()),
    )
    context = {
        "caption": caption,
        "topic": "Mark 10:33-40",
        "brand": _new_nature_brand(),
        "content_result": {},
        "knowledge_evidence": _mark_evidence(),
    }
    result = asyncio.run(step.async_run(context))
    assert result["evidence_validation"]["status"] == "verified"
    assert result["evidence_validation"]["supporting_source_ids"]
    assert context["claim_verification"]["ok"] is True


def test_generate_content_step_rechecks_claim_after_each_repair(monkeypatch):
    import services.content_evidence as content_evidence
    from models.media_artifact import MediaArtifact
    from workflows.post_workflow import GenerateContentStep

    monkeypatch.setattr(
        content_evidence, "validate_editorial_specificity", lambda _caption: (True, "ok")
    )
    monkeypatch.setattr(
        content_evidence, "validate_caption_evidence",
        lambda _caption, _sources: (True, "ok", ["ebible:MRK:10:33"]),
    )

    class PromptBuilder:
        last_used_axis = None

        def build_post_prompt(self, **_kwargs):
            return "Grounded New Nature prompt."

    class Engine:
        def __init__(self):
            self.calls = 0
            self.prompts = []

        async def generate_post(self, **kwargs):
            self.calls += 1
            self.prompts.append(kwargs["base_prompt"])
            captions = {
                1: 'Mark 10:33-40 says the Son of Man was "handed over to us".',
                2: "Mark 10:33-40 records Jesus predicting his death.",
                3: (
                    "Mark 10:33-40 records Jesus telling the Twelve that the Son of "
                    "Man would be delivered to the chief priests and scribes and "
                    "rise after three days. This passage invites us to weigh our "
                    "own desire for status."
                ),
            }
            return {
                "caption": captions[self.calls],
                "publishable": True,
                "image_bytes": None,
                "media_artifact": MediaArtifact.no_media(),
            }

    class ScriptedVerifier:
        async def verify(self, *, caption, **_kwargs):
            if "records Jesus predicting his death" in caption:
                return {
                    "claims": [
                        {
                            "claim": "Jesus predicted his death",
                            "kind": "fact",
                            "support_status": "unsupported",
                            "source_ids": [],
                            "evidence_span": "",
                        }
                    ]
                }
            return {"claims": _supported_mark_claims()}

    brand = _new_nature_brand()
    engine = Engine()
    step = GenerateContentStep(
        content_engine=engine,
        brand=brand,
        ai_profile=SimpleNamespace(build_system_prompt=lambda **_kwargs: "profile"),
        prompt_builder=PromptBuilder(),
        claim_verifier=ScriptedVerifier(),
    )

    async def no_axis():
        return None

    async def no_themes():
        return {}

    monkeypatch.setattr(step, "_fetch_last_used_axis", no_axis)
    monkeypatch.setattr(step, "_warm_theme_cache", no_themes)

    context = {
        "topic": "Mark 10:33-40",
        "knowledge_context": "Supplied WEB passage.",
        "knowledge_evidence": _mark_evidence(),
        "platform": "facebook",
    }
    result = asyncio.run(step.async_run(context))

    assert engine.calls == 3
    assert result["publishable"] is True
    assert context["claim_verification"]["ok"] is True
    # The repair prompt must carry the claim failure, not only the caption.
    assert "claim_verification" in engine.prompts[2]


def test_publish_step_blocks_new_nature_without_claim_verification():
    from workflows.base import StepFailure
    from workflows.post_workflow import PublishStep

    step = PublishStep(registry=object(), brand=_new_nature_brand())
    context = {
        "topic": "Mark 10:33-40",
        "content_result": {},
        "scripture_reference_alignment": {"ok": True},
        "content_review_status": "approved",
        "validation_result": _approved_policy_validator(),
        "evidence_validation": {"status": "verified"},
        "semantic_review": {"approved": True, "status": "advisory"},
    }
    with pytest.raises(StepFailure) as excinfo:
        asyncio.run(step.async_run(context))
    assert excinfo.value.code == "new_nature_claim_verification_not_enforced"


def test_publish_step_blocks_new_nature_with_empty_support_ids():
    from workflows.base import StepFailure
    from workflows.post_workflow import PublishStep

    step = PublishStep(registry=object(), brand=_new_nature_brand())
    context = {
        "topic": "Mark 10:33-40",
        "content_result": {},
        "scripture_reference_alignment": {"ok": True},
        "claim_verification": {
            "ok": True,
            "status": "verified",
            "requires_support": True,
            "has_fact_claims": True,
            "supporting_source_ids": [],
        },
        "content_review_status": "approved",
        "validation_result": _approved_policy_validator(),
        "evidence_validation": {"status": "verified"},
        "semantic_review": {"approved": True, "status": "advisory"},
    }
    with pytest.raises(StepFailure) as excinfo:
        asyncio.run(step.async_run(context))
    assert excinfo.value.code == "new_nature_claim_verification_missing_support"
