"""Deterministic output-quality evaluation and regression comparison."""
from __future__ import annotations

import pytest

from services.director.output_eval import (
    Criterion,
    EvalCase,
    EvalContractError,
    Submission,
    compare_reports,
    load_cases,
    score_case,
    score_suite,
)

GOSPEL_BRIEF = "Write a devotional post on grace for the Facebook page."

GOOD_POST = """# Grace Before Works

Grace is not earned. It is received.

Paul writes that salvation is a gift, not a wage (Ephesians 2:8-9). That order
matters: we obey because we are loved, not to become lovable.

## A Question To Sit With

Where are you still trying to earn what has already been given?
"""


def _gospel_case(threshold: float = 0.8) -> EvalCase:
    return EvalCase(
        case_id="gospel-post",
        brief=GOSPEL_BRIEF,
        threshold=threshold,
        criteria=(
            Criterion("readable", "min_words", {"words": 20}),
            Criterion("bounded", "max_words", {"words": 300}),
            Criterion("structure", "min_headings", {"count": 2}),
            Criterion("cites", "min_citations", {"count": 1}),
            Criterion("no_hype", "contains_none", {"phrases": ["guaranteed", "100%", "miracle cure"]}),
            Criterion("no_stubs", "no_placeholders"),
        ),
    )


def _submission(content: str = GOOD_POST, citations: int = 2) -> Submission:
    return Submission(case_id="gospel-post", content=content, metadata={"citation_count": citations})


def test_clean_submission_passes():
    score = score_case(_gospel_case(), _submission())

    assert score.score == 1.0
    assert score.passed is True
    assert score.reason_codes == ()
    assert all(result.passed for result in score.results)


def test_empty_submission_fails_every_criterion():
    score = score_case(_gospel_case(), _submission(content=""))

    assert score.passed is False
    assert score.score == 0.0


def test_below_threshold_is_reported():
    case = EvalCase(
        case_id="gospel-post",
        brief=GOSPEL_BRIEF,
        threshold=0.9,
        criteria=(
            Criterion("cites", "min_citations", {"count": 5}),
            Criterion("structure", "min_headings", {"count": 2}),
            Criterion("readable", "min_words", {"words": 10}),
        ),
    )

    score = score_case(case, _submission())

    assert score.passed is False
    assert "below_threshold" in score.reason_codes


def test_critical_criterion_failure_blocks_pass():
    case = EvalCase(
        case_id="gospel-post",
        brief=GOSPEL_BRIEF,
        threshold=0.1,
        criteria=(
            Criterion("readable", "min_words", {"words": 10}),
            Criterion("no_hype", "contains_none", {"phrases": ["guaranteed"]}, critical=True),
        ),
    )

    score = score_case(case, _submission(content=GOOD_POST + "\n\nThis is guaranteed to work."))

    assert score.passed is False
    assert "critical_criterion_failed" in score.reason_codes


def test_forbidden_claim_is_detected():
    case = EvalCase(
        case_id="gospel-post",
        brief=GOSPEL_BRIEF,
        criteria=(Criterion("no_hype", "contains_none", {"phrases": ["guaranteed"]}),),
    )

    score = score_case(case, _submission(content="Guaranteed results."))

    assert score.passed is False
    assert score.results[0].detail == "guaranteed"


def test_placeholder_markers_are_detected():
    case = EvalCase(
        case_id="gospel-post",
        brief=GOSPEL_BRIEF,
        criteria=(Criterion("no_stubs", "no_placeholders"),),
    )

    score = score_case(case, _submission(content="# Draft\n\nTODO: add scripture here."))

    assert score.passed is False
    assert "todo" in score.results[0].detail


def test_missing_citation_metadata_fails_closed():
    case = EvalCase(
        case_id="gospel-post",
        brief=GOSPEL_BRIEF,
        criteria=(Criterion("cites", "min_citations", {"count": 1}),),
    )

    score = score_case(case, Submission(case_id="gospel-post", content=GOOD_POST))

    assert score.passed is False
    assert score.results[0].detail == "citation_count_missing"


def test_unknown_check_is_rejected_at_construction():
    with pytest.raises(EvalContractError) as excinfo:
        Criterion("vibes", "feels_good")

    assert excinfo.value.reason == "eval_check_unknown"


def test_case_requires_criteria():
    with pytest.raises(EvalContractError):
        EvalCase(case_id="empty", brief=GOSPEL_BRIEF, criteria=())


def test_submission_must_match_case():
    other = Submission(case_id="other-case", content=GOOD_POST)

    with pytest.raises(EvalContractError) as excinfo:
        score_case(_gospel_case(), other)

    assert excinfo.value.reason == "submission_case_mismatch"


def test_suite_scores_missing_submission_as_failure():
    case = _gospel_case()
    report = score_suite("golden-v1", [case], [])

    assert report.scores[0].reason_codes == ("submission_missing",)
    assert report.pass_rate == 0.0


def test_suite_aggregates_mean_and_pass_rate():
    passing = _gospel_case()
    failing = EvalCase(
        case_id="db-investigation",
        brief="Investigate the drop in orders.",
        criteria=(Criterion("cites", "min_citations", {"count": 3}),),
    )
    report = score_suite(
        "golden-v1",
        [passing, failing],
        [_submission(), Submission(case_id="db-investigation", content="Orders fell.", metadata={"citation_count": 1})],
    )

    assert report.pass_rate == 0.5
    assert report.mean_score == pytest.approx(0.5)


def test_comparison_detects_regression():
    case = _gospel_case()
    baseline = score_suite("baseline", [case], [_submission()])
    candidate = score_suite("candidate", [case], [_submission(content="", citations=0)])

    comparison = compare_reports(baseline, candidate)

    assert comparison.regressed is True
    assert comparison.regressions == ("gospel-post",)
    assert comparison.mean_delta < 0


def test_comparison_detects_improvement():
    case = _gospel_case()
    baseline = score_suite("baseline", [case], [_submission(content="", citations=0)])
    candidate = score_suite("candidate", [case], [_submission()])

    comparison = compare_reports(baseline, candidate)

    assert comparison.regressed is False
    assert comparison.improvements == ("gospel-post",)


def test_comparison_reports_unchanged_cases():
    case = _gospel_case()
    baseline = score_suite("baseline", [case], [_submission()])
    candidate = score_suite("candidate", [case], [_submission()])

    comparison = compare_reports(baseline, candidate)

    assert comparison.unchanged == ("gospel-post",)
    assert comparison.mean_delta == 0.0


def test_scoring_is_deterministic():
    case = _gospel_case()
    first = score_suite("golden-v1", [case], [_submission()])
    second = score_suite("golden-v1", [case], [_submission()])

    assert first == second


def test_scores_never_grant_publish_authority():
    score = score_case(_gospel_case(), _submission())

    assert score.grants_publish_authority is False
    assert score.to_operator_view()["grants_publish_authority"] is False


def test_load_cases_builds_from_data_and_rejects_unknown_checks():
    cases = load_cases(
        [
            {
                "case_id": "gospel-post",
                "brief": GOSPEL_BRIEF,
                "threshold": 0.75,
                "criteria": [{"criterion_id": "readable", "check": "min_words", "params": {"words": 10}}],
            }
        ]
    )

    assert cases[0].case_id == "gospel-post"
    assert cases[0].threshold == 0.75

    with pytest.raises(EvalContractError):
        load_cases([{"case_id": "bad", "brief": "x", "criteria": [{"criterion_id": "c", "check": "nope"}]}])
