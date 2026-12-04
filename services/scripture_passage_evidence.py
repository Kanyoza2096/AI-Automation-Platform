"""Strict retrieval qualification for Scripture passage evidence.

A verse reference inside a devotional is not a Bible text source. Passage
evidence must be a promoted knowledge entry whose exact content version,
source snapshot, tenant binding, rights basis, translation, and reference
are all explicit. This module never approves, promotes, or writes knowledge.
"""
from __future__ import annotations

import hashlib
import os
import re
from typing import Any
from urllib.parse import urlparse


SCRIPTURE_PASSAGE_SOURCE_TYPE = "bible_passage_text"
_ALLOWED_RIGHTS_STATUS = {"public_domain", "licensed", "permission_granted"}
_REFERENCE_RE = re.compile(
    r"(?i)\\b(?:(?:1|2|3)\\s+)?[A-Z][A-Za-z]+(?:\\s+[A-Za-z]+){0,3}"
    r"\\s+\\d{1,3}:\\d{1,3}(?:\\s*[-–]\\s*\\d{1,3}(?::\\d{1,3})?)?"
)


def normalize_scripture_reference(value: Any) -> str:
    """Normalize punctuation/spacing while retaining book and verse digits."""
    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())


def scripture_reference_from_topic(topic: str) -> str | None:
    """Extract a leading passage reference from an editorial topic, if present."""
    match = _REFERENCE_RE.search(str(topic or ""))
    return match.group(0).strip() if match else None


def is_legacy_devotional_commentary(entry: Any) -> bool:
    """Identify New Nature's legacy Spurgeon entries as commentary, never Scripture text."""
    metadata = getattr(entry, "metadata", None)
    metadata = metadata if isinstance(metadata, dict) else {}
    return (
        str(getattr(entry, "doc_type", "") or "").casefold() == "scripture_reflection"
        and str(metadata.get("source") or "").casefold() == "spurgeon_morneve"
        and bool(str(getattr(entry, "content", "") or "").strip())
    )


def is_promoted_scripture_passage(
    entry: Any,
    *,
    workspace_id: str,
    brand_id: str,
    requested_reference: str | None = None,
    snapshot_secret: str | None = None,
) -> bool:
    """Return True only for a currently promoted, scoped, rights-described passage.

    The signed snapshot and evidence-review promotion fields prevent ordinary
    knowledge ingestion from declaring a passage verified merely by setting
    metadata. The existing evidence reviewer/promotion process remains the
    authority; this helper only consumes its output.
    """
    if not workspace_id or not brand_id:
        return False
    if workspace_id.strip().lower() in {"default", "unbound", "platform"}:
        return False
    if str(getattr(entry, "workspace_id", "") or "") != workspace_id:
        return False
    if str(getattr(entry, "brand_id", "") or "") != brand_id:
        return False

    content = str(getattr(entry, "content", "") or "").strip()
    metadata = getattr(entry, "metadata", None)
    if not content or not isinstance(metadata, dict):
        return False
    if str(getattr(entry, "doc_type", "") or "").casefold() != SCRIPTURE_PASSAGE_SOURCE_TYPE:
        return False
    if metadata.get("source_type") != SCRIPTURE_PASSAGE_SOURCE_TYPE:
        return False
    if metadata.get("verified") is not True:
        return False
    if str(metadata.get("evidence_status") or "").casefold() == "stale":
        return False

    reference = str(metadata.get("scripture_reference") or "").strip()
    if not reference:
        return False
    if requested_reference and (
        normalize_scripture_reference(reference)
        != normalize_scripture_reference(requested_reference)
    ):
        return False

    translation = str(metadata.get("translation") or "").strip()
    translation_version = str(metadata.get("translation_version") or "").strip()
    source_name = str(metadata.get("source_name") or "").strip()
    source_id = str(metadata.get("source_id") or "").strip()
    source_url = str(metadata.get("source_url") or "").strip()
    rights_status = str(metadata.get("rights_status") or "").strip().lower()
    rights_basis = str(metadata.get("rights_basis") or "").strip()
    parsed_url = urlparse(source_url)
    if (
        not translation
        or not translation_version
        or not source_name
        or not source_id
        or source_id.startswith("unverified-entry:")
        or parsed_url.scheme != "https"
        or not parsed_url.hostname
        or rights_status not in _ALLOWED_RIGHTS_STATUS
        or len(rights_basis) < 12
    ):
        return False

    # The exact content version must be the one that the evidence reviewer
    # approved and the database promotion RPC promoted.
    content_sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest()
    if metadata.get("evidence_content_sha256") != content_sha256:
        return False
    if not str(metadata.get("evidence_review_case_id") or "").strip():
        return False
    if not str(metadata.get("evidence_reviewed_by") or "").strip():
        return False
    if not str(metadata.get("evidence_reviewed_at") or "").strip():
        return False
    if metadata.get("passage_text_sha256") != content_sha256:
        return False

    secret = snapshot_secret if snapshot_secret is not None else os.getenv(
        "KDO_KB_SOURCE_SNAPSHOT_HMAC_SECRET", ""
    )
    try:
        from services.autonomous_knowledge_evidence_reviewer import (
            verify_source_snapshot_attestation,
        )
        return verify_source_snapshot_attestation(metadata, workspace_id, secret)
    except Exception:
        return False


def format_scripture_passage_context(entry: Any) -> str:
    """Serialize passage evidence with visible reference, translation and provenance."""
    metadata = getattr(entry, "metadata", None)
    metadata = metadata if isinstance(metadata, dict) else {}
    source_id = str(metadata.get("source_id") or "").strip()
    reference = str(metadata.get("scripture_reference") or "").strip()
    translation = str(metadata.get("translation") or "").strip()
    source_name = str(metadata.get("source_name") or "").strip()
    source_url = str(metadata.get("source_url") or "").strip()
    content = str(getattr(entry, "content", "") or "").strip()
    return (
        f"[source_id={source_id};verified=true]\\n"
        f"[source_type={SCRIPTURE_PASSAGE_SOURCE_TYPE};scripture_reference={reference};"
        f"translation={translation};translation_version={metadata.get('translation_version')};"
        f"source_name={source_name};source_url={source_url}]\\n"
        f"{content}"
    )


def format_legacy_devotional_context(entry: Any) -> str:
    """Serialize a Spurgeon reflection as unverified devotional commentary only."""
    metadata = getattr(entry, "metadata", None)
    metadata = metadata if isinstance(metadata, dict) else {}
    source_reference = str(metadata.get("scripture") or "").strip()
    source_date = str(metadata.get("date") or "").strip()
    time_of_day = str(metadata.get("time_of_day") or "").strip()
    entry_id = str(getattr(entry, "id", "") or "").strip()
    content = str(getattr(entry, "content", "") or "").strip()
    return (
        f"[source_id={entry_id};verified=false]\\n"
        f"[source_type=devotional_commentary;original_source=spurgeon_morneve;"
        f"scripture_reference={source_reference};source_date={source_date};"
        f"time_of_day={time_of_day}]\\n"
        "This is a historical devotional reflection, not the biblical passage text.\\n"
        f"{content}"
    )


__all__ = [
    "SCRIPTURE_PASSAGE_SOURCE_TYPE",
    "normalize_scripture_reference",
    "scripture_reference_from_topic",
    "is_legacy_devotional_commentary",
    "is_promoted_scripture_passage",
    "format_scripture_passage_context",
    "format_legacy_devotional_context",
]
