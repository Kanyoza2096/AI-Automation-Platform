"""Deterministic output-quality evaluation for Director deliverables.

``cognition/evaluation.py`` scores decision traces: regret, false suppression,
calibration. It answers "was the decision sound". It cannot answer "is the thing
we produced any good", because it never looks at the artifact.

That is the gap this module fills. It scores a submission against a rubric of
cheap deterministic checks and, more importantly, compares two runs so a
regression in output quality becomes visible instead of arguable.

Everything here is pure: no model calls, no network, no persistence. A score is
evidence about quality, never an authorisation to publish - ``grants_publish_authority``
is always ``False`` and verification stays with WP-04.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from statistics import mean
from typing import Any

OUTPUT_EVAL_SCHEMA = "kdo.director.output-eval.v1"
COMPARISON_SCHEMA = "kdo.director.output-eval-comparison.v1"

DEFAULT_PLACEHOLDERS = ("todo", "tbd", "lorem ipsum", "[insert", "placeholder", "xxx")
MAX_CONTENT_CHARS = 200_000


class EvalContractError(ValueError):
    def __init__(self, reason: str, *, detail: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


def _text(value: Any, *, name: str, limit: int = 128) -> str:
    raw = "" if value is None else str(value).strip()
    if not raw:
        raise EvalContractError(f"{name}_required")
    if len(raw) > limit:
        raise EvalContractError(f"{name}_too_long")
    return raw


def _positive(value: Any, *, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise EvalContractError(f"{name}_invalid") from None
    if number <= 0:
        raise EvalContractError(f"{name}_must_be_positive")
    return number


CheckFn = Callable[[str, Mapping[str, Any], Mapping[str, Any]], tuple[bool, str]]


def _check_non_empty(content: str, metadata: Mapping[str, Any], params: Mapping[str, Any]) -> tuple[bool, str]:
    return bool(content.strip()), "" if content.strip() else "content_empty"


def _check_min_words(content: str, metadata: Mapping[str, Any], params: Mapping[str, Any]) -> tuple[bool, str]:
    required = int(params.get("words", 0))
    actual = len(content.split())
    return actual >= required, f"words={actual}<{required}" if actual < required else ""


def _check_max_words(content: str, metadata: Mapping[str, Any], params: Mapping[str, Any]) -> tuple[bool, str]:
    limit = int(params.get("words", 0))
    actual = len(content.split())
    return actual <= limit, f"words={actual}>{limit}" if actual > limit else ""


def _phrases(params: Mapping[str, Any], key: str) -> tuple[str, ...]:
    raw = params.get(key) or ()
    if isinstance(raw, str):
        raw = (raw,)
    return tuple(str(item).strip().lower() for item in raw if str(item).strip())


def _check_contains_all(content: str, metadata: Mapping[str, Any], params: Mapping[str, Any]) -> tuple[bool, str]:
    haystack = content.lower()
    missing = [phrase for phrase in _phrases(params, "phrases") if phrase not in haystack]
    return not missing, ",".join(missing[:5])


def _check_contains_none(content: str, metadata: Mapping[str, Any], params: Mapping[str, Any]) -> tuple[bool, str]:
    haystack = content.lower()
    present = [phrase for phrase in _phrases(params, "phrases") if phrase in haystack]
    return not present, ",".join(present[:5])


def _check_no_placeholders(content: str, metadata: Mapping[str, Any], params: Mapping[str, Any]) -> tuple[bool, str]:
    markers = _phrases(params, "markers") or DEFAULT_PLACEHOLDERS
    haystack = content.lower()
    found = [marker for marker in markers if marker in haystack]
    return not found, ",".join(found[:5])


def _check_min_citations(content: str, metadata: Mapping[str, Any], params: Mapping[str, Any]) -> tuple[bool, str]:
    required = int(params.get("count", 1))
    if "citation_count" not in metadata:
        return False, "citation_count_missing"
    try:
        actual = int(metadata["citation_count"])
    except (TypeError, ValueError):
        return False, "citation_count_invalid"
    return actual >= required, f"citations={actual}<{required}" if actual < required else ""


def _check_min_headings(content: str, metadata: Mapping[str, Any], params: Mapping[str, Any]) -> tuple[bool, str]:
    required = int(params.get("count", 1))
    actual = sum(1 for line in content.splitlines() if line.lstrip().startswith("#"))
    return actual >= required, f"headings={actual}<{required}" if actual < required else ""


CHECKS: dict[str, CheckFn] = {
    "non_empty": _check_non_empty,
    "min_words": _check_min_words,
    "max_words": _check_max_words,
    "contains_all": _check_contains_all,
    "contains_none": _check_contains_none,
    "no_placeholders": _check_no_placeholders,
    "min_citations": _check_min_citations,
    "min_headings": _check_min_headings,
}


@dataclass(frozen=True)
class Criterion:
    criterion_id: str
    check: str
    params: Mapping[str, Any] = field(default_factory=dict)
    weight: float = 1.0
    critical: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "criterion_id", _text(self.criterion_id, name="criterion_id", limit=64))
        check = _text(self.check, name="criterion_check", limit=32)
        if check not in CHECKS:
            raise EvalContractError("eval_check_unknown", detail=check)
        object.__setattr__(self, "check", check)
        object.__setattr__(self, "weight", _positive(self.weight, name="criterion_weight"))
        if not isinstance(self.critical, bool):
            raise EvalContractError("criterion_critical_invalid")
        object.__setattr__(self, "params", dict(self.params or {}))

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "criterion_id": self.criterion_id,
            "check": self.check,
            "weight": self.weight,
            "critical": self.critical,
        }


@dataclass(frozen=True)
class EvalCase:
    case_id: str
    brief: str
    criteria: tuple[Criterion, ...]
    threshold: float = 0.8

    def __post_init__(self) -> None:
        object.__setattr__(self, "case_id", _text(self.case_id, name="case_id", limit=64))
        object.__setattr__(self, "brief", _text(self.brief, name="case_brief", limit=4000))
        if not self.criteria:
            raise EvalContractError("case_criteria_required")
        if not all(isinstance(criterion, Criterion) for criterion in self.criteria):
            raise EvalContractError("case_criterion_invalid")
        threshold = float(self.threshold)
        if not 0.0 < threshold <= 1.0:
            raise EvalContractError("case_threshold_invalid")
        object.__setattr__(self, "threshold", threshold)


@dataclass(frozen=True)
class Submission:
    case_id: str
    content: str
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "case_id", _text(self.case_id, name="submission_case_id", limit=64))
        content = "" if self.content is None else str(self.content)
        if len(content) > MAX_CONTENT_CHARS:
            raise EvalContractError("submission_too_large")
        object.__setattr__(self, "content", content)
        object.__setattr__(self, "metadata", dict(self.metadata or {}))


@dataclass(frozen=True)
class CriterionResult:
    criterion_id: str
    check: str
    passed: bool
    weight: float
    critical: bool
    detail: str = ""

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "criterion_id": self.criterion_id,
            "check": self.check,
            "passed": self.passed,
            "weight": self.weight,
            "critical": self.critical,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class CaseScore:
    case_id: str
    score: float
    passed: bool
    results: tuple[CriterionResult, ...] = ()
    reason_codes: tuple[str, ...] = ()
    schema_version: str = OUTPUT_EVAL_SCHEMA

    @property
    def grants_publish_authority(self) -> bool:
        return False

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "score": round(float(self.score), 4),
            "passed": self.passed,
            "reason_codes": list(self.reason_codes),
            "grants_publish_authority": self.grants_publish_authority,
            "results": [result.to_operator_view() for result in self.results],
        }


@dataclass(frozen=True)
class EvalReport:
    suite_id: str
    scores: tuple[CaseScore, ...] = ()
    mean_score: float = 0.0
    pass_rate: float = 0.0
    schema_version: str = OUTPUT_EVAL_SCHEMA

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "suite_id": self.suite_id,
            "mean_score": round(float(self.mean_score), 4),
            "pass_rate": round(float(self.pass_rate), 4),
            "cases": [score.to_operator_view() for score in self.scores],
        }


@dataclass(frozen=True)
class ComparisonReport:
    baseline_suite: str
    candidate_suite: str
    regressions: tuple[str, ...] = ()
    improvements: tuple[str, ...] = ()
    unchanged: tuple[str, ...] = ()
    mean_delta: float = 0.0
    schema_version: str = COMPARISON_SCHEMA

    @property
    def regressed(self) -> bool:
        return bool(self.regressions)

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "baseline_suite": self.baseline_suite,
            "candidate_suite": self.candidate_suite,
            "regressed": self.regressed,
            "mean_delta": round(float(self.mean_delta), 4),
            "regressions": list(self.regressions),
            "improvements": list(self.improvements),
            "unchanged": list(self.unchanged),
        }


def score_case(case: EvalCase, submission: Submission) -> CaseScore:
    if case.case_id != submission.case_id:
        raise EvalContractError("submission_case_mismatch", detail=f"{case.case_id}!={submission.case_id}")

    # Negative checks (max_words, contains_none, no_placeholders) pass vacuously on
    # empty content, which would score an empty artifact above zero. Short-circuit.
    if not submission.content.strip():
        return CaseScore(
            case_id=case.case_id,
            score=0.0,
            passed=False,
            results=tuple(
                CriterionResult(
                    criterion_id=criterion.criterion_id,
                    check=criterion.check,
                    passed=False,
                    weight=criterion.weight,
                    critical=criterion.critical,
                    detail="content_empty",
                )
                for criterion in case.criteria
            ),
            reason_codes=("content_empty",),
        )

    results: list[CriterionResult] = []
    total_weight = 0.0
    earned = 0.0

    for criterion in case.criteria:
        passed, detail = CHECKS[criterion.check](submission.content, submission.metadata, criterion.params)
        results.append(
            CriterionResult(
                criterion_id=criterion.criterion_id,
                check=criterion.check,
                passed=bool(passed),
                weight=criterion.weight,
                critical=criterion.critical,
                detail=detail,
            )
        )
        total_weight += criterion.weight
        if passed:
            earned += criterion.weight

    score = earned / total_weight if total_weight else 0.0
    critical_failed = any(result.critical and not result.passed for result in results)
    passed = score >= case.threshold and not critical_failed

    reasons: list[str] = []
    if critical_failed:
        reasons.append("critical_criterion_failed")
    if score < case.threshold:
        reasons.append("below_threshold")

    return CaseScore(
        case_id=case.case_id,
        score=score,
        passed=passed,
        results=tuple(results),
        reason_codes=tuple(reasons),
    )


def score_suite(suite_id: str, cases: Sequence[EvalCase], submissions: Sequence[Submission]) -> EvalReport:
    suite = _text(suite_id, name="suite_id", limit=128)
    by_case = {submission.case_id: submission for submission in submissions}

    scores: list[CaseScore] = []
    for case in cases:
        submission = by_case.get(case.case_id)
        if submission is None:
            scores.append(
                CaseScore(
                    case_id=case.case_id,
                    score=0.0,
                    passed=False,
                    reason_codes=("submission_missing",),
                )
            )
            continue
        scores.append(score_case(case, submission))

    mean_score = mean([score.score for score in scores]) if scores else 0.0
    pass_rate = (sum(1 for score in scores if score.passed) / len(scores)) if scores else 0.0

    return EvalReport(suite_id=suite, scores=tuple(scores), mean_score=mean_score, pass_rate=pass_rate)


def compare_reports(baseline: EvalReport, candidate: EvalReport) -> ComparisonReport:
    """Detect quality regressions between two runs of the same suite."""

    base = {score.case_id: score for score in baseline.scores}
    cand = {score.case_id: score for score in candidate.scores}

    regressions: list[str] = []
    improvements: list[str] = []
    unchanged: list[str] = []

    for case_id in sorted(set(base) & set(cand)):
        was, now = base[case_id], cand[case_id]
        if was.passed and not now.passed:
            regressions.append(case_id)
        elif now.passed and not was.passed:
            improvements.append(case_id)
        else:
            unchanged.append(case_id)

    delta = candidate.mean_score - baseline.mean_score

    return ComparisonReport(
        baseline_suite=baseline.suite_id,
        candidate_suite=candidate.suite_id,
        regressions=tuple(regressions),
        improvements=tuple(improvements),
        unchanged=tuple(unchanged),
        mean_delta=delta,
    )


def load_cases(payload: Iterable[Mapping[str, Any]]) -> tuple[EvalCase, ...]:
    """Build cases from JSON-able data.

    Unknown checks raise at construction, so a malformed rubric fails loudly
    instead of silently scoring nothing.
    """

    cases: list[EvalCase] = []
    for item in payload or ():
        criteria = tuple(
            Criterion(
                criterion_id=criterion.get("criterion_id"),
                check=criterion.get("check"),
                params=criterion.get("params") or {},
                weight=criterion.get("weight", 1.0),
                critical=bool(criterion.get("critical", False)),
            )
            for criterion in item.get("criteria") or ()
        )
        cases.append(
            EvalCase(
                case_id=item.get("case_id"),
                brief=item.get("brief"),
                criteria=criteria,
                threshold=item.get("threshold", 0.8),
            )
        )
    return tuple(cases)
