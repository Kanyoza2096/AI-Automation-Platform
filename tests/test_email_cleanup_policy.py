from __future__ import annotations

from datetime import datetime, timedelta, timezone

from services.email_cleanup_policy import assess_cleanup_candidate


NOW = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)


def _message(*, labels=None, age_days=45):
    received = NOW - timedelta(days=age_days)
    return {
        "labelIds": labels or ["CATEGORY_PROMOTIONS"],
        "internalDate": str(int(received.timestamp() * 1000)),
    }


def _parsed(*, subject="Special offers this week", body="A promotional message."):
    return {"subject": subject, "body": body}


def test_cleanup_only_considers_gmail_promotions_category():
    result = assess_cleanup_candidate(
        _message(labels=["CATEGORY_PERSONAL"]),
        _parsed(body="Unsubscribe " + ("weekly deals " * 40)),
        now=NOW,
    )
    assert result.eligible_for_llm is False
    assert result.reason == "not_gmail_promotions"


def test_cleanup_never_trashes_starred_or_important_messages():
    for label in ("STARRED", "IMPORTANT", "SENT", "DRAFT"):
        result = assess_cleanup_candidate(
            _message(labels=["CATEGORY_PROMOTIONS", label]),
            _parsed(body="Unsubscribe " + ("weekly deals " * 40)),
            now=NOW,
        )
        assert result.eligible_for_llm is False
        assert result.reason == "protected_gmail_label"


def test_cleanup_ignores_promotions_younger_than_minimum_age():
    result = assess_cleanup_candidate(
        _message(age_days=29),
        _parsed(body="Unsubscribe " + ("weekly deals " * 40)),
        min_age_days=30,
        now=NOW,
    )
    assert result.eligible_for_llm is False
    assert result.reason == "message_not_old_enough"


def test_cleanup_protects_financial_and_account_security_content():
    for subject in ("Your invoice is ready", "Security alert: new sign-in"):
        result = assess_cleanup_candidate(
            _message(),
            _parsed(subject=subject, body="Unsubscribe " + ("weekly deals " * 40)),
            now=NOW,
        )
        assert result.eligible_for_llm is False
        assert result.reason == "protected_content_signal"


def test_old_promotions_newsletter_with_unsubscribe_is_deterministic_candidate():
    result = assess_cleanup_candidate(
        _message(),
        _parsed(body="Weekly offers. " + ("Special price today. " * 20) + "Unsubscribe"),
        now=NOW,
    )
    assert result.eligible_for_llm is True
    assert result.deterministic_ignore is True
    assert result.confidence == 0.985


def test_other_old_promotions_require_semantic_llm_decision():
    result = assess_cleanup_candidate(
        _message(),
        _parsed(body="A longer promotional message without a footer. " * 5),
        now=NOW,
    )
    assert result.eligible_for_llm is True
    assert result.deterministic_ignore is False
    assert result.reason == "old_promotions_requires_semantic_review"
