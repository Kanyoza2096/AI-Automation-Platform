"""Decision-context normalization shared by Director and the Action Kernel.

A blank or whitespace-only decision id is not authorization. Normalizing at the
input boundary keeps every downstream gate (mission admission, approval,
durable outbox, Action Kernel execution) consistent without manufacturing a
decision.
"""
from __future__ import annotations

from typing import Any, Optional


def normalize_decision_id(value: Any) -> Optional[str]:
    """Return a stripped decision id, or None when missing/blank."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


__all__ = ["normalize_decision_id"]
