from datetime import datetime, timedelta, timezone

import pytest

from services.director.orchestration.failure_policy import (
    DEPENDENCY,
    PERMANENT,
    POLICY,
    PROVIDER,
    TIMEOUT,
    TRANSIENT,
    UNCERTAIN,
    FailureClassification,
    RetryPolicy,
    assess_retry,
    classify_failure,
)


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"error": "connection reset by peer"}, TRANSIENT),
        ({"error": "permanent validation failure"}, PERMANENT),
        ({"reason_code": "POLICY_DENIED"}, POLICY),
        ({"error": "permission denied by workspace policy"}, POLICY),
        ({"reason_code": "ACCESS_DENIED"}, POLICY),
        ({"error": "unauthorized operator"}, POLICY),
        ({"error": "deadline exceeded while waiting"}, TIMEOUT),
        ({"error": "provider quota exhausted"}, PROVIDER),
        ({"dependency_failed": True}, DEPENDENCY),
        ({"error": "unexpected opaque failure"}, UNCERTAIN),
        ({"status": "blocked"}, DEPENDENCY),
        ({"status": "cancelled"}, POLICY),
    ],
)
def test_failure_classification_covers_all_categories(kwargs, expected):
    classification = classify_failure(**kwargs)

    assert classification.category == expected
    assert classification.read_only is True
    assert classification.automatic_retry_permitted is False
    assert classification.execution_authority_granted is False
    assert classification.requires_operator_review is True


def test_retryable_and_reconciliation_flags_follow_category():
    assert classify_failure(error="connection reset").retryable is True
    assert classify_failure(error="deadline exceeded").retryable is True
    assert classify_failure(error="deadline exceeded").requires_reconciliation is True
    assert classify_failure(error="provider quota exhausted").requires_reconciliation is True
    assert classify_failure(reason_code="POLICY_DENIED").retryable is False
    assert classify_failure(error="unexpected opaque failure").retryable is False


def test_failure_classification_rejects_inconsistent_retry_flags():
    with pytest.raises(ValueError, match="failure_retryability_inconsistent"):
        FailureClassification(
            category=TRANSIENT,
            reason_code="transient_failure",
            retryable=False,
            requires_reconciliation=False,
            requires_operator_review=True,
        )

    with pytest.raises(ValueError, match="failure_reconciliation_requirement_inconsistent"):
        FailureClassification(
            category=TIMEOUT,
            reason_code="timeout_failure",
            retryable=True,
            requires_reconciliation=False,
            requires_operator_review=True,
        )


def test_retry_policy_rejects_invalid_bounds():
    with pytest.raises(ValueError, match="max_attempts_must_be_between_1_and_10"):
        RetryPolicy(max_attempts=0)
    with pytest.raises(ValueError, match="max_backoff_seconds_must_be_at_least_base_backoff_seconds"):
        RetryPolicy(base_backoff_seconds=10.0, max_backoff_seconds=5.0)
    with pytest.raises(ValueError, match="max_elapsed_seconds_must_be_positive"):
        RetryPolicy(max_elapsed_seconds=0)
    with pytest.raises(ValueError, match="retryable_categories_invalid"):
        RetryPolicy(retryable_categories=frozenset({"not-a-category"}))


def test_retry_assessment_permits_transient_with_exponential_backoff():
    now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
    assessment = assess_retry(
        classification=classify_failure(error="connection reset"),
        policy=RetryPolicy(
            max_attempts=3,
            base_backoff_seconds=5.0,
            max_backoff_seconds=20.0,
            max_elapsed_seconds=60.0,
        ),
        attempts_used=2,
        first_attempt_at=now - timedelta(seconds=10),
        now=now,
    )

    assert assessment.retry_permitted is True
    assert assessment.attempts_remaining == 1
    assert assessment.next_backoff_seconds == 10.0
    assert assessment.requires_reconciliation is False
    assert assessment.automatic_retry_permitted is False
    assert assessment.read_only is True
    assert assessment.execution_authority_granted is False
    assert assessment.reason_codes == ("retry_permitted_within_bounds",)


def test_timeout_requires_reconciliation_before_retry():
    now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
    classification = classify_failure(error="deadline exceeded")

    blocked = assess_retry(
        classification=classification,
        attempts_used=1,
        first_attempt_at=now - timedelta(seconds=5),
        now=now,
        reconciled=False,
    )
    assert blocked.retry_permitted is False
    assert "reconciliation_required_before_retry" in blocked.reason_codes

    permitted = assess_retry(
        classification=classification,
        attempts_used=1,
        first_attempt_at=now - timedelta(seconds=5),
        now=now,
        reconciled=True,
    )
    assert permitted.retry_permitted is True


def test_retry_assessment_denies_permanent_and_policy_failures():
    now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
    for classification in (
        classify_failure(error="permanent validation failure"),
        classify_failure(reason_code="POLICY_DENIED"),
    ):
        assessment = assess_retry(
            classification=classification,
            attempts_used=1,
            first_attempt_at=now - timedelta(seconds=5),
            now=now,
        )
        assert assessment.retry_permitted is False
        assert "failure_category_not_retryable" in assessment.reason_codes


def test_retry_assessment_enforces_attempt_elapsed_and_budget_limits():
    now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
    classification = classify_failure(error="connection reset")

    attempt_limited = assess_retry(
        classification=classification,
        policy=RetryPolicy(max_attempts=3),
        attempts_used=3,
        first_attempt_at=now - timedelta(seconds=5),
        now=now,
    )
    assert attempt_limited.retry_permitted is False
    assert "retry_attempt_limit_exceeded" in attempt_limited.reason_codes

    elapsed_limited = assess_retry(
        classification=classification,
        policy=RetryPolicy(max_elapsed_seconds=30.0),
        attempts_used=1,
        first_attempt_at=now - timedelta(seconds=31),
        now=now,
    )
    assert elapsed_limited.retry_permitted is False
    assert "retry_elapsed_limit_exceeded" in elapsed_limited.reason_codes

    budget_limited = assess_retry(
        classification=classification,
        policy=RetryPolicy(max_cost_usd=1.0),
        attempts_used=1,
        first_attempt_at=now - timedelta(seconds=5),
        now=now,
        cost_used_usd=1.0,
    )
    assert budget_limited.retry_permitted is False
    assert "retry_budget_exhausted" in budget_limited.reason_codes


def test_retry_assessment_rejects_naive_timestamps():
    classification = FailureClassification(
        category=TRANSIENT,
        reason_code="transient_failure",
        retryable=True,
        requires_reconciliation=False,
        requires_operator_review=True,
    )
    with pytest.raises(ValueError, match="retry_timestamps_must_be_timezone_aware"):
        assess_retry(
            classification=classification,
            attempts_used=1,
            first_attempt_at=datetime(2026, 12, 5, 12, 0),
            now=datetime(2026, 12, 5, 12, 1),
        )
