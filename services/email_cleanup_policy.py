"""Conservative candidate gate for automatic Gmail cleanup.

Only old Gmail-classified Promotions messages are candidates. Important,
starred, sent, draft, security, financial, transactional and account-access
messages are protected before any LLM decision or mailbox mutation.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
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
    r"\\b(?:" + "|".join(re.escape(term) for term in PROTECTED_TERMS) + r")\\b",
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
    min_age_days: int = 30,
    now: datetime | None = None,
) -> CleanupCandidate:
    """Gate candidates conservatively; this function never performs actions."""
    labels = {
        str(item).strip().upper()
        for item in (message.get("labelIds") or [])
        if str(item).strip()
    }
    if "CATEGORY_PROMOTIONS" not in labels:
        return CleanupCandidate(False, False, 0.0, "not_gmail_promotions")
    if labels.intersection(PROTECTED_LABELS):
        return CleanupCandidate(False, False, 0.0, "protected_gmail_label")

    try:
        internal_date_ms = int(message.get("internalDate") or 0)
        received_at = datetime.fromtimestamp(internal_date_ms / 1000, tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return CleanupCandidate(False, False, 0.0, "message_date_unavailable")

    current = now or datetime.now(timezone.utc)
    if received_at > current - timedelta(days=max(30, min(int(min_age_days), 365))):
        return CleanupCandidate(False, False, 0.0, "message_not_old_enough")

    subject = str(parsed.get("subject") or "")
    body = str(parsed.get("body") or "")
    text = f"{subject}\\n{body}"
    if _PROTECTED_RE.search(text):
        return CleanupCandidate(False, False, 0.0, "protected_content_signal")

    # An old Promotions-labelled newsletter with a real unsubscribe footer is
    # the only deterministic deletion class. Other eligible Promotions mail
    # requires a semantic IGNORE decision at the stricter confidence threshold.
    if "unsubscribe" in body.lower() and len(body) >= 200:
        return CleanupCandidate(
            True, True, 0.985, "old_promotions_newsletter_with_unsubscribe"
        )
    return CleanupCandidate(True, False, 0.0, "old_promotions_requires_semantic_review")
