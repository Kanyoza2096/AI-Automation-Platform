"""Golden eval gate: reference submissions must keep scoring what baseline.json records.

This is the regression gate for output quality. If a rubric check changes
behaviour - tighter word counts, a new placeholder marker, a different
threshold - one of these scores moves and CI fails with the diff.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from services.director.output_eval import (
    CaseScore,
    CriterionResult,
    EvalReport,
    Submission,
    compare_reports,
    load_cases,
    score_suite,
)

FIXTURES = Path(__file__).parent / "fixtures" / "director_eval"


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def _cases():
    return load_cases(_load("cases.json")["cases"])


def _submissions():
    return [
        Submission(case_id=item["case_id"], content=item["content"], metadata=item.get("metadata") or {})
        for item in _load("submissions.json")["submissions"]
    ]


def _report() -> EvalReport:
    return score_suite("director-golden-v1", _cases(), _submissions())


def _baseline_report(baseline: dict) -> EvalReport:
    scores = []
    for case_id, entry in baseline["cases"].items():
        results = tuple(
            CriterionResult(criterion_id=criterion, check="recorded", passed=False, weight=1.0, critical=False)
            for criterion in entry["failed_criteria"]
        )
        scores.append(
            CaseScore(
                case_id=case_id,
                score=entry["score"],
                passed=entry["passed"],
                results=results,
            )
        )
    return EvalReport(
        suite_id=baseline["suite_id"],
        scores=tuple(scores),
        mean_score=baseline["mean_score"],
        pass_rate=baseline["pass_rate"],
    )


def test_reference_submissions_match_recorded_baseline():
    baseline = _load("baseline.json")
    report = _report()

    assert report.mean_score == pytest.approx(baseline["mean_score"], abs=1e-6)
    assert report.pass_rate == pytest.approx(baseline["pass_rate"], abs=1e-6)

    for score in report.scores:
        recorded = baseline["cases"][score.case_id]
        failed = [result.criterion_id for result in score.results if not result.passed]
        assert score.score == pytest.approx(recorded["score"], abs=1e-6), score.case_id
        assert score.passed is recorded["passed"], score.case_id
        assert failed == recorded["failed_criteria"], score.case_id


def test_golden_suite_shows_no_regressions_against_baseline():
    comparison = compare_reports(_baseline_report(_load("baseline.json")), _report())

    assert comparison.regressions == ()
    assert comparison.regressed is False
    assert comparison.mean_delta == pytest.approx(0.0, abs=1e-6)


def test_fixtures_cover_the_same_cases():
    case_ids = {case.case_id for case in _cases()}
    submission_ids = {submission.case_id for submission in _submissions()}
    baseline_ids = set(_load("baseline.json")["cases"])

    assert case_ids == submission_ids == baseline_ids


def test_gate_has_teeth_when_a_critical_criterion_loses_evidence():
    cases = _cases()
    submissions = _submissions()
    degraded = [
        Submission(case_id=sub.case_id, content=sub.content, metadata={} if sub.case_id == "faith-devotional" else sub.metadata)
        for sub in submissions
    ]

    report = score_suite("director-golden-v1", cases, degraded)
    comparison = compare_reports(_report(), report)

    assert comparison.regressed is True
    assert comparison.regressions == ("faith-devotional",)


def test_gate_detects_a_placeholder_slipping_through():
    with_stub = [
        Submission(
            case_id=sub.case_id,
            content=(
                sub.content + "\n\nTODO: confirm the numbers."
                if sub.case_id == "commerce-reconciliation"
                else sub.content
            ),
            metadata=sub.metadata,
        )
        for sub in _submissions()
    ]

    comparison = compare_reports(_report(), score_suite("director-golden-v1", _cases(), with_stub))

    assert comparison.regressions == ("commerce-reconciliation",)
