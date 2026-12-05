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
    r"(?i)\b(?:(?:1|2|3)\s+)?[A-Z][A-Za-z]+(?:\s+[A-Za-z]+){0,3}"
    r"\s+\d{1,3}:\d{1,3}(?:\s*[-–]\s*\d{1,3}(?::\d{1,3})?)?"
)


def normalize_scripture_reference(value: Any) -> str:
    """Normalize punctuation/spacing while retaining book and verse digits."""
    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())


def scripture_reference_from_topic(topic: str) -> str | None:
    """Extract a passage reference from a topic, if one is present."""
    match = _REFERENCE_RE.search(str(topic or ""))
    return match.group(0).strip() if match else None


_REFERENCE_COMPONENTS_RE = re.compile(
    r"(?i)^(?P<book>(?:(?:1|2|3)\s+)?[A-Za-z]+(?:\s+[A-Za-z]+){0,3})\s+"
    r"(?P<chapter>\d{1,3}):(?P<start>\d{1,3})"
    r"(?:\s*[-–]\s*(?:(?P<end_chapter>\d{1,3}):)?(?P<end>\d{1,3}))?$"
)
_MAX_AGGREGATED_RANGE_VERSES = 50


def _scripture_reference_components(value: Any) -> tuple[str, int, int, int, str] | None:
    """Parse a single-chapter reference; cross-chapter ranges fail closed."""
    match = _REFERENCE_COMPONENTS_RE.fullmatch(str(value or "").strip())
    if not match or match.group("end_chapter") is not None:
        return None
    book = match.group("book").strip()
    chapter = int(match.group("chapter"))
    start = int(match.group("start"))
    end = int(match.group("end") or start)
    if chapter < 1 or start < 1 or end < start:
        return None
    if end - start + 1 > _MAX_AGGREGATED_RANGE_VERSES:
        return None
    return normalize_scripture_reference(book), chapter, start, end, book


def scripture_verse_references(value: Any) -> list[str]:
    """Expand a bounded same-chapter reference into exact single-verse keys."""
    components = _scripture_reference_components(value)
    if components is None:
        return []
    _book_key, chapter, start, end, book = components
    return [f"{book} {chapter}:{verse}" for verse in range(start, end + 1)]


def is_legacy_devotional_commentary(entry: Any) -> bool:
    """Identify New Nature's legacy Spurgeon entries as commentary, never Scripture text."""
    metadata = getattr(entry, "metadata", None)
    metadata = metadata if isinstance(metadata, dict) else {}
    # A brand-scoped retrieval exclusion is reversible and does not alter
    # verification, promotion, or lightweight-gate state. Excluded legacy
    # material remains stored but is not supplied as devotional context.
    if metadata.get("retrieval_excluded") is True:
        return False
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
    """Consume only a currently promoted, scoped, rights-described Bible passage.

    The signed snapshot and evidence-review promotion fields prevent ordinary
    knowledge ingestion from declaring a passage verified merely by setting
    metadata. The existing evidence reviewer/promotion process remains the
    authority; this helper never approves or promotes an entry.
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
        or any(ch.isspace() for ch in source_id)
        or parsed_url.scheme != "https"
        or not parsed_url.hostname
        or parsed_url.username
        or parsed_url.password
        or rights_status not in _ALLOWED_RIGHTS_STATUS
        or len(rights_basis) < 12
    ):
        return False

    content_sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest()
    if metadata.get("evidence_content_sha256") != content_sha256:
        return False
    if metadata.get("passage_text_sha256") != content_sha256:
        return False
    if not str(metadata.get("evidence_review_case_id") or "").strip():
        return False
    if not str(metadata.get("evidence_reviewed_by") or "").strip():
        return False
    if not str(metadata.get("evidence_reviewed_at") or "").strip():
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


def collect_promoted_scripture_verse_range(
    entries: list[Any],
    *,
    requested_reference: str,
    workspace_id: str,
    brand_id: str,
    snapshot_secret: str | None = None,
) -> list[Any]:
    """Return a complete, provenance-consistent range or no verses at all.

    Every verse must independently satisfy the existing promoted-passage
    verifier. Gaps, duplicate source IDs, mixed editions/rights/source hosts,
    cross-chapter requests, and oversized ranges fail closed.
    """
    expected_references = scripture_verse_references(requested_reference)
    if len(expected_references) < 2:
        return []

    expected_keys = [normalize_scripture_reference(ref) for ref in expected_references]
    expected_key_set = set(expected_keys)
    groups: dict[tuple[str, ...], dict[str, list[Any]]] = {}

    for entry in entries or []:
        metadata = getattr(entry, "metadata", None)
        if not isinstance(metadata, dict):
            continue
        reference = str(metadata.get("scripture_reference") or "").strip()
        components = _scripture_reference_components(reference)
        if components is None:
            continue
        book_key, chapter, start, end, _book = components
        if start != end:
            continue
        reference_key = normalize_scripture_reference(reference)
        if reference_key not in expected_key_set:
            continue
        if not is_promoted_scripture_passage(
            entry,
            workspace_id=workspace_id,
            brand_id=brand_id,
            requested_reference=reference,
            snapshot_secret=snapshot_secret,
        ):
            continue

        source_url = urlparse(str(metadata.get("source_url") or ""))
        compatibility_key = (
            book_key,
            str(chapter),
            str(metadata.get("translation") or "").strip(),
            str(metadata.get("translation_version") or "").strip(),
            str(metadata.get("source_name") or "").strip(),
            str(metadata.get("rights_status") or "").strip().lower(),
            str(metadata.get("rights_basis") or "").strip(),
            str(metadata.get("trust_class") or "").strip().casefold(),
            str(source_url.hostname or "").casefold(),
        )
        groups.setdefault(compatibility_key, {}).setdefault(reference_key, []).append(entry)

    # Do not assemble a range from unrelated editions or publishers. Stable
    # lexical ordering makes duplicate selection deterministic between runs.
    for verse_map in groups.values():
        if not all(key in verse_map for key in expected_keys):
            continue
        selected: list[Any] = []
        used_source_ids: set[str] = set()
        for reference_key in expected_keys:
            candidates = sorted(
                verse_map[reference_key],
                key=lambda item: str(
                    (getattr(item, "metadata", {}) or {}).get("source_id") or ""
                ),
            )
            chosen = None
            for candidate in candidates:
                metadata = getattr(candidate, "metadata", {})
                source_id = str(metadata.get("source_id") or "").strip()
                if source_id and source_id not in used_source_ids:
                    chosen = candidate
                    used_source_ids.add(source_id)
                    break
            if chosen is None:
                break
            selected.append(chosen)
        if len(selected) == len(expected_references):
            return selected
    return []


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
        f"[source_id={source_id};verified=true]\n"
        f"[source_type={SCRIPTURE_PASSAGE_SOURCE_TYPE};scripture_reference={reference};"
        f"translation={translation};translation_version={metadata.get('translation_version')};"
        f"source_name={source_name};source_url={source_url}]\n"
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
        f"[source_id={entry_id};verified=false]\n"
        "[source_type=devotional_commentary;original_source=spurgeon_morneve;"
        f"scripture_reference={source_reference};source_date={source_date};"
        f"time_of_day={time_of_day}]\n"
        "This is a historical devotional reflection, not the biblical passage text.\n"
        f"{content}"
    )


__all__ = [
    "SCRIPTURE_PASSAGE_SOURCE_TYPE",
    "normalize_scripture_reference",
    "scripture_reference_from_topic",
    "scripture_verse_references",
    "collect_promoted_scripture_verse_range",
    "is_legacy_devotional_commentary",
    "is_promoted_scripture_passage",
    "format_scripture_passage_context",
    "format_legacy_devotional_context",
]
