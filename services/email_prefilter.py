"""Conservative deterministic email pre-filter for the read-only triage path.

Only unmistakable automated sender identities are short-circuited. Ambiguous
messages are escalated to the shared LLM gateway. Rules never mutate Gmail.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from email.utils import parseaddr
from typing import Literal


Category = Literal["URGENT", "REPLY_NEEDED", "FYI", "IGNORE"]


@dataclass(frozen=True)
class PrefilterResult:
    category: Category | None
    reason: str
    confidence: float


# Deliberately narrow: domain-wide rules (e.g. github.com or stripe.com) can
# hide real human/security/billing messages and are therefore not trusted.
_AUTOMATED_LOCAL_PARTS = (
    re.compile(r"^(?:no-?reply|donotreply|do-not-reply)(?:[+._-].*)?$", re.I),
    re.compile(r"^(?:notifications?|automated|mailer-daemon)(?:[+._-].*)?$", re.I),
)


def prefilter_email(*, sender: str, subject: str, body: str) -> PrefilterResult:
    """Return FYI for unmistakable automated senders; None means use the LLM.

    The result is a classification only. It is never permission to archive,
    delete, mark read, reply, or otherwise change the mailbox.
    """
    del subject, body  # Not used to make unsafe keyword-only assumptions.
    _display_name, address = parseaddr(str(sender or ""))
    address = address.strip().lower()
    if "@" not in address:
        return PrefilterResult(None, "sender_identity_ambiguous", 0.0)
    local_part, domain = address.rsplit("@", 1)
    if not local_part or not domain or "." not in domain:
        return PrefilterResult(None, "sender_identity_ambiguous", 0.0)

    if any(pattern.fullmatch(local_part) for pattern in _AUTOMATED_LOCAL_PARTS):
        return PrefilterResult(
            "FYI",
            f"deterministic_automated_sender:{local_part[:40]}@{domain[:80]}",
            0.90,
        )

    return PrefilterResult(None, "no_high_confidence_rule", 0.0)
