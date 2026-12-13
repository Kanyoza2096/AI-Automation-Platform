"""Conservative candidate gate for automatic Gmail cleanup.

All Inbox messages are considered regardless of category or age. Important,
starred, sent, draft, security, financial, transactional and account-access
messages are protected before any LLM decision or mailbox mutation.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping


PROTECTED_LABELS = frozenset({"STARRED", "IMPORTANT", "SENT", "DRAFT"})
PROTECTED_TERMS = (
    "security", "verify", "verification", "password", "sign in", "login",
    "unauthorized", "account access", "account alert", "payment", "paid",
    "invoice", "receipt", "order", "shipment", "shipping", "delivery",
    "refund", "subscription renewal", "booking", "reservation", "ticket",
    "flight", "hotel", "bank", "tax", "insurance", "medical", "health",
    "legal", "court", "school", "university", "employment", "job offer",
)
_PROTECTED_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(term) for term in PROTECTED_TERMS) + r")\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class CleanupCandidate:
    eligible_for_llm: bool
    deterministic_ignore: bool
    confidence: float
    reason: str


def assess_cleanup_candidate(
    message: Mapping[str, Any],
    parsed: Mapping[str, Any],
    *,
    min_age_days: int = 0,
    now: datetime | None = None,
) -> CleanupCandidate:
    """Gate candidates conservatively; this function never performs actions."""
    labels = {
        str(item).strip().upper()
        for item in (message.get("labelIds") or [])
        if str(item).strip()
    }
    if "INBOX" not in labels:
        return CleanupCandidate(False, False, 0.0, "not_in_inbox")
    if labels.intersection(PROTECTED_LABELS):
        return CleanupCandidate(False, False, 0.0, "protected_gmail_label")

    subject = str(parsed.get("subject") or "")
    body = str(parsed.get("body") or "")
    text = f"{subject}\n{body}"
    if _PROTECTED_RE.search(text):
        return CleanupCandidate(False, False, 0.0, "protected_content_signal")

    # An Inbox newsletter with a real unsubscribe footer is
    # the only deterministic Trash class. Other eligible Promotions mail
    # requires a semantic IGNORE decision at the stricter confidence threshold.
    if "unsubscribe" in body.lower() and len(body) >= 200:
        return CleanupCandidate(
            True, True, 0.985, "inbox_newsletter_with_unsubscribe"
        )
    return CleanupCandidate(True, False, 0.0, "inbox_message_requires_semantic_review")
