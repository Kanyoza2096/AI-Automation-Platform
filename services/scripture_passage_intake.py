"""Prepare Scripture passage candidates without activating evidence gates.

This intake boundary validates a caller-supplied passage record and creates a
non-authoritative candidate envelope. It does not fetch a URL, write knowledge,
create a review case, sign a source snapshot, approve rights, or promote evidence.
Workspace and brand identity must come from trusted server-side context.
"""
from __future__ import annotations

import hashlib
from typing import Any
from urllib.parse import urlparse

from services.scripture_passage_evidence import (
    normalize_scripture_reference,
    scripture_reference_from_topic,
)

_ALLOWED_RIGHTS_CLAIMS = {"public_domain", "licensed", "permission_granted"}
_ALLOWED_FIELDS = {
    "scripture_reference",
    "translation",
    "translation_version",
    "content",
    "source_name",
    "source_id",
    "source_url",
    "rights_status",
    "rights_basis",
}
_MAX_CONTENT_CHARS = 30_000
_MAX_FIELD_CHARS = 500


class ScripturePassageIntakeError(ValueError):
    """A supplied passage record is malformed or outside the intake contract."""


def _required_text(record: dict[str, Any], field: str, *, max_chars: int = _MAX_FIELD_CHARS) -> str:
    value = record.get(field)
    if not isinstance(value, str):
        raise ScripturePassageIntakeError(f"{field}_must_be_text")
    value = value.strip()
    if not value:
        raise ScripturePassageIntakeError(f"{field}_required")
    if len(value) > max_chars:
        raise ScripturePassageIntakeError(f"{field}_too_long")
    if "\x00" in value:
        raise ScripturePassageIntakeError(f"{field}_contains_invalid_character")
    return value


def prepare_scripture_passage_candidate(
    record: dict[str, Any],
    *,
    workspace_id: str,
    brand_id: str,
) -> dict[str, Any]:
    """Validate a supplied passage and return a quarantined, non-promotable draft.

    The tenant identifiers are supplied separately by trusted server code, not
    accepted from the record. Unknown input keys are rejected to prevent
    caller-supplied verification, review, attestation, or promotion fields from
    being copied into the candidate.

    A valid result means only that the record matches the intake shape. It does
    not establish source authenticity, translation rights, factual accuracy, or
    permission to publish. Nothing is persisted or sent to a downstream gate.
    """
    if not isinstance(record, dict):
        raise ScripturePassageIntakeError("record_must_be_an_object")
    if not isinstance(workspace_id, str) or not workspace_id.strip():
        raise ScripturePassageIntakeError("trusted_workspace_id_required")
    if not isinstance(brand_id, str) or not brand_id.strip():
        raise ScripturePassageIntakeError("trusted_brand_id_required")
    if workspace_id.strip().lower() in {"default", "unbound", "platform"}:
        raise ScripturePassageIntakeError("trusted_workspace_binding_required")
    unknown = set(record) - _ALLOWED_FIELDS
    missing = _ALLOWED_FIELDS - set(record)
    if unknown:
        raise ScripturePassageIntakeError("unsupported_or_governance_field_supplied")
    if missing:
        raise ScripturePassageIntakeError(
            "required_fields_missing:" + ",".join(sorted(missing))
        )

    reference = _required_text(record, "scripture_reference")
    extracted_reference = scripture_reference_from_topic(reference)
    if (
        not extracted_reference
        or normalize_scripture_reference(extracted_reference)
        != normalize_scripture_reference(reference)
    ):
        raise ScripturePassageIntakeError("scripture_reference_must_be_explicit_book_chapter_verse")

    translation = _required_text(record, "translation")
    translation_version = _required_text(record, "translation_version")
    content = _required_text(record, "content", max_chars=_MAX_CONTENT_CHARS)
    if len(content) < 10:
        raise ScripturePassageIntakeError("passage_content_too_short")

    source_name = _required_text(record, "source_name")
    source_id = _required_text(record, "source_id")
    if source_id.startswith("unverified-entry:") or any(ch.isspace() for ch in source_id):
        raise ScripturePassageIntakeError("source_id_must_be_stable_and_unambiguous")
    source_url = _required_text(record, "source_url", max_chars=2_000)
    parsed_url = urlparse(source_url)
    if (
        parsed_url.scheme.casefold() != "https"
        or not parsed_url.hostname
        or parsed_url.username
        or parsed_url.password
    ):
        raise ScripturePassageIntakeError("source_url_must_be_absolute_https_without_credentials")

    rights_status = _required_text(record, "rights_status").casefold()
    if rights_status not in _ALLOWED_RIGHTS_CLAIMS:
        raise ScripturePassageIntakeError("rights_status_not_recognized")
    rights_basis = _required_text(record, "rights_basis", max_chars=2_000)
    if len(rights_basis) < 20:
        raise ScripturePassageIntakeError("rights_basis_needs_specific_detail")

    content_sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest()
    candidate_identity = "|".join(
        (
            workspace_id.strip(),
            brand_id.strip(),
            normalize_scripture_reference(reference),
            translation.casefold(),
            translation_version.casefold(),
            source_name.casefold(),
            source_id,
            source_url,
            rights_status,
            rights_basis,
            content_sha256,
        )
    )
    candidate_id = "scripture-intake:" + hashlib.sha256(
        candidate_identity.encode("utf-8")
    ).hexdigest()

    return {
        "candidate_id": candidate_id,
        "workspace_id": workspace_id.strip(),
        "brand_id": brand_id.strip(),
        "doc_type": "bible_passage_text",
        "content": content,
        "metadata": {
            "source_type": "bible_passage_text",
            "scripture_reference": reference,
            "translation": translation,
            "translation_version": translation_version,
            "source_name": source_name,
            "source_id": source_id,
            "source_url": source_url,
            # These are submitter claims pending independent rights review.
            "rights_status": rights_status,
            "rights_basis": rights_basis,
            "rights_review_status": "not_reviewed",
            "intake_schema_version": 1,
            "intake_status": "candidate_only",
            "trusted_source_capture_status": "not_captured",
            "evidence_review_status": "not_submitted",
            "intake_content_sha256": content_sha256,
            # Hard negative values: an intake candidate is never verified.
            "verified": False,
            "approval_granted": False,
            "publishing_evidence_authorized": False,
        },
        "disposition": {
            "persisted": False,
            "source_fetched": False,
            "snapshot_signed": False,
            "review_created": False,
            "approved": False,
            "promoted": False,
            "publishing_authorized": False,
        },
    }


__all__ = [
    "ScripturePassageIntakeError",
    "prepare_scripture_passage_candidate",
]
