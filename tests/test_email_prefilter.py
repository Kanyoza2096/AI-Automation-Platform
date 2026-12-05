from services.email_prefilter import prefilter_email


def test_unmistakable_noreply_sender_is_classified_without_llm():
    result = prefilter_email(
        sender="GitHub <noreply@github.com>",
        subject="A notification",
        body="A notification body",
    )
    assert result.category == "FYI"
    assert result.confidence >= 0.85
    assert result.reason.startswith("deterministic_automated_sender:")


def test_notifications_sender_is_classified_without_llm():
    result = prefilter_email(
        sender="notifications@example.org",
        subject="A product notification",
        body="New features are available this week.",
    )
    assert result.category == "FYI"
    assert result.confidence == 0.90


def test_human_sender_with_urgent_subject_is_escalated_to_llm():
    result = prefilter_email(
        sender="Person <person@example.com>",
        subject="URGENT: please review",
        body="Please respond today",
    )
    assert result.category is None
    assert result.reason == "consequential_subject_requires_llm"


def test_github_domain_is_not_globally_suppressed():
    result = prefilter_email(
        sender="engineer@github.com",
        subject="Please review this",
        body="A personal message",
    )
    assert result.category is None


def test_ambiguous_sender_is_escalated():
    result = prefilter_email(
        sender="Not a valid sender",
        subject="Hello",
        body="Message",
    )
    assert result.category is None
    assert result.reason == "sender_identity_ambiguous"


def test_rules_only_classify_and_do_not_authorize_mailbox_actions():
    result = prefilter_email(
        sender="noreply@example.com",
        subject="Receipt",
        body="Thanks",
    )
    assert result.category == "FYI"
    assert not hasattr(result, "action")


def test_automated_sender_with_security_signal_is_escalated():
    result = prefilter_email(
        sender="notifications@example.org",
        subject="Security alert: new sign-in",
        body="Review this account activity",
    )
    assert result.category is None
    assert result.reason == "consequential_subject_requires_llm"
