"""Deterministic contract for scheduled content mission intake.

This module builds and validates a durable request envelope only. It does not
admit a Director mission, start an agent, or authorise external actions.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import date, datetime, timezone
from typing import Any, Mapping

REQUEST_SCHEMA = "kdo.director.scheduled-content-mission-request.v1"
_REQUEST_NAMESPACE = uuid.UUID("3e6957fd-b34e-44e4-83f7-c96a59b4e63d")
_MANUAL_IDEMPOTENCY_NAMESPACE = uuid.UUID("a1f4c2d6-6b7e-4c2a-9d3f-1e5b8c7a2f90")
_VALID_SOURCES = {"scheduled", "queued_retry", "dead_letter_retry"}
_INVALID_WORKSPACE_IDS = {"", "default", "unbound", "platform"}


def derive_manual_request_nonce(
    workspace_id: str, idempotency_key: str | None,
) -> str | None:
    """Map a client idempotency key to a stable manual Director request nonce.

    A manual retry that presents the same idempotency key inside the same
    workspace must resolve to the same ``request_id`` (and therefore the same
    correlation id and request fingerprint) so the durable inbox dedupes it to a
    single mission. ``None`` is returned when no key is supplied so the caller
    can mint a fresh nonce for a genuinely new request.
    """
    key = str(idempotency_key or "").strip()
    workspace = str(workspace_id or "").strip()
    if not key or not workspace:
        return None
    return str(
        uuid.uuid5(
            _MANUAL_IDEMPOTENCY_NAMESPACE, f"manual-intake|{workspace}|{key}"
        )
    )


def _canonical_sha256(value: Mapping[str, Any]) -> str:
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        allow_nan=False, default=str,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def build_scheduled_mission_request(
    *,
    workspace_id: str,
    brand_id: str,
    automation_job_id: str,
    job_id: str,
    automation_job_idempotency_key: str,
    slot_date: str | date,
    slot_hour: int,
    timezone_name: str,
    platform: str,
    source: str = "scheduled",
    scheduled_post_id: str | None = None,
    scheduled_post_caption: str | None = None,
    scheduled_post_scheduled_for: str | None = None,
) -> dict[str, Any]:
    """Build a stable, tenant-scoped request envelope for one scheduled slot."""
    workspace = str(workspace_id or "").strip()
    brand = str(brand_id or "").strip()
    automation_job = str(automation_job_id or "").strip()
    public_job = str(job_id or "").strip()
    job_key = str(automation_job_idempotency_key or "").strip()
    zone = str(timezone_name or "").strip()
    target_platform = str(platform or "").strip().lower()
    trigger = str(source or "").strip().lower()

    if not workspace or workspace.lower() in _INVALID_WORKSPACE_IDS:
        raise ValueError("scheduled_mission_workspace_required")
    if not brand or not automation_job or not public_job or not job_key:
        raise ValueError("scheduled_mission_job_identity_required")
    if len(workspace) > 128 or len(brand) > 128 or len(automation_job) > 128:
        raise ValueError("scheduled_mission_identity_too_long")
    if len(public_job) > 128 or len(job_key) > 160:
        raise ValueError("scheduled_mission_job_key_too_long")
    if isinstance(slot_hour, bool) or not isinstance(slot_hour, int) or not 0 <= slot_hour <= 23:
        raise ValueError("scheduled_mission_slot_hour_invalid")
    if not zone or len(zone) > 100 or not target_platform or len(target_platform) > 40:
        raise ValueError("scheduled_mission_slot_context_invalid")
    if trigger not in _VALID_SOURCES:
        raise ValueError("scheduled_mission_source_invalid")

    try:
        slot_day = date.fromisoformat(slot_date) if isinstance(slot_date, str) else slot_date
    except (TypeError, ValueError) as exc:
        raise ValueError("scheduled_mission_slot_date_invalid") from exc
    if not isinstance(slot_day, date):
        raise ValueError("scheduled_mission_slot_date_invalid")

    # The automation job's own idempotency identity is the canonical slot key.
    idempotency_key = f"scheduled-content:{job_key}"
    if len(idempotency_key) > 190:
        raise ValueError("scheduled_mission_idempotency_key_too_long")
    identity = f"{workspace}|{idempotency_key}"
    request_id = str(uuid.uuid5(_REQUEST_NAMESPACE, identity))
    correlation_id = str(uuid.uuid5(_REQUEST_NAMESPACE, f"correlation|{identity}"))

    request = {
        "schema_version": REQUEST_SCHEMA,
        "request_id": request_id,
        "workspace_id": workspace,
        "brand_id": brand,
        "automation_job_id": automation_job,
        "job_id": public_job,
        "automation_job_idempotency_key": job_key,
        "idempotency_key": idempotency_key,
        "correlation_id": correlation_id,
        # The source describes the scheduled mission class, not the delivery
        # attempt. Normalising retries keeps the same automation-job request
        # fingerprint stable across scheduler recovery paths.
        "trigger_source": "scheduled",
        "scheduled_slot": {
            "date": slot_day.isoformat(),
            "hour": slot_hour,
            "timezone": zone,
        },
        "platform": target_platform,
        "objective": (
            "Fulfil the brand's scheduled content slot using its approved brand, "
            "audience, editorial, and evidence requirements."
        ),
        "expected_outcome": (
            "A reviewed content draft with supporting evidence and a governed "
            "publication proposal for the existing authorised publishing path."
        ),
        "governance": {
            "advisory_only": True,
            "mission_admission_required": True,
            "external_actions_authorized": False,
            "publishing_must_use_existing_action_kernel": True,
        },
    }
    if scheduled_post_id is not None or scheduled_post_caption is not None or scheduled_post_scheduled_for is not None:
        if any(item is not None and not isinstance(item, str) for item in (
            scheduled_post_id, scheduled_post_caption, scheduled_post_scheduled_for,
        )):
            raise ValueError("scheduled_mission_source_record_fields_must_be_text")
        source_id = str(scheduled_post_id or "").strip()
        caption = str(scheduled_post_caption or "").strip()
        scheduled_for_value = str(scheduled_post_scheduled_for or "").strip()
        if not source_id or len(source_id) > 128:
            raise ValueError("scheduled_mission_source_record_id_invalid")
        if not caption or len(caption) > 5000:
            raise ValueError("scheduled_mission_source_record_caption_invalid")
        if not scheduled_for_value or len(scheduled_for_value) > 64:
            raise ValueError("scheduled_mission_source_record_scheduled_for_invalid")
        try:
            parsed_scheduled_for = datetime.fromisoformat(scheduled_for_value.replace("Z", "+00:00"))
        except (TypeError, ValueError) as exc:
            raise ValueError("scheduled_mission_source_record_scheduled_for_invalid") from exc
        if parsed_scheduled_for.tzinfo is None:
            raise ValueError("scheduled_mission_source_record_scheduled_for_timezone_required")
        request["source_record"] = {
            "type": "scheduled_post",
            "id": source_id,
            "caption": caption,
            "scheduled_for": parsed_scheduled_for.astimezone(timezone.utc).isoformat(),
        }
    request["request_fingerprint"] = _canonical_sha256(request)
    validate_scheduled_mission_request(request)
    return request


def validate_scheduled_mission_request(request: Mapping[str, Any]) -> dict[str, Any]:
    """Validate envelope shape, tenant identity and deterministic fingerprint."""
    if not isinstance(request, Mapping):
        raise ValueError("scheduled_mission_request_must_be_object")
    value = dict(request)
    if value.get("schema_version") != REQUEST_SCHEMA:
        raise ValueError("scheduled_mission_schema_version_invalid")
    required_text = (
        "request_id", "workspace_id", "brand_id", "automation_job_id", "job_id",
        "automation_job_idempotency_key", "idempotency_key", "correlation_id",
        "trigger_source", "platform", "request_fingerprint",
    )
    for key in required_text:
        item = value.get(key)
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"scheduled_mission_{key}_required")
    workspace = value["workspace_id"].strip()
    if workspace.lower() in _INVALID_WORKSPACE_IDS:
        raise ValueError("scheduled_mission_workspace_invalid")
    if value["trigger_source"] != "scheduled":
        raise ValueError("scheduled_mission_source_invalid")
    if (
        len(value["workspace_id"]) > 128
        or len(value["brand_id"]) > 128
        or len(value["automation_job_id"]) > 128
        or len(value["job_id"]) > 128
        or len(value["automation_job_idempotency_key"]) > 160
        or len(value["idempotency_key"]) > 190
        or len(value["platform"]) > 40
    ):
        raise ValueError("scheduled_mission_identity_too_long")
    for key in ("objective", "expected_outcome"):
        if not isinstance(value.get(key), str) or not value[key].strip() or len(value[key]) > 4000:
            raise ValueError(f"scheduled_mission_{key}_invalid")
    slot = value.get("scheduled_slot")
    if not isinstance(slot, dict) or set(slot) != {"date", "hour", "timezone"}:
        raise ValueError("scheduled_mission_slot_invalid")
    try:
        date.fromisoformat(str(slot["date"]))
    except (TypeError, ValueError) as exc:
        raise ValueError("scheduled_mission_slot_date_invalid") from exc
    hour = slot["hour"]
    if isinstance(hour, bool) or not isinstance(hour, int) or not 0 <= hour <= 23:
        raise ValueError("scheduled_mission_slot_hour_invalid")
    if not isinstance(slot["timezone"], str) or not slot["timezone"].strip():
        raise ValueError("scheduled_mission_slot_timezone_invalid")

    source_record = value.get("source_record")
    if source_record is not None:
        if (
            not isinstance(source_record, dict)
            or set(source_record) != {"type", "id", "caption", "scheduled_for"}
        ):
            raise ValueError("scheduled_mission_source_record_invalid")
        if source_record.get("type") != "scheduled_post":
            raise ValueError("scheduled_mission_source_record_type_invalid")
        source_id = source_record.get("id")
        caption = source_record.get("caption")
        scheduled_for_value = source_record.get("scheduled_for")
        if (
            not isinstance(source_id, str) or not source_id.strip()
            or source_id != source_id.strip() or len(source_id) > 128
        ):
            raise ValueError("scheduled_mission_source_record_id_invalid")
        if (
            not isinstance(caption, str) or not caption.strip()
            or caption != caption.strip() or len(caption) > 5000
        ):
            raise ValueError("scheduled_mission_source_record_caption_invalid")
        if (
            not isinstance(scheduled_for_value, str)
            or not scheduled_for_value or len(scheduled_for_value) > 64
        ):
            raise ValueError("scheduled_mission_source_record_scheduled_for_invalid")
        try:
            parsed_scheduled_for = datetime.fromisoformat(scheduled_for_value.replace("Z", "+00:00"))
        except (TypeError, ValueError) as exc:
            raise ValueError("scheduled_mission_source_record_scheduled_for_invalid") from exc
        if parsed_scheduled_for.tzinfo is None:
            raise ValueError("scheduled_mission_source_record_scheduled_for_timezone_required")
        if parsed_scheduled_for.astimezone(timezone.utc).isoformat() != scheduled_for_value:
            raise ValueError("scheduled_mission_source_record_scheduled_for_not_canonical")

    nerve = value.pop("_nerve", None)
    if nerve is not None:
        if not isinstance(nerve, dict):
            raise ValueError("scheduled_mission_nerve_envelope_invalid")
        if nerve.get("event_name") not in (
            None, "director.scheduled_content_mission.requested"
        ):
            raise ValueError("scheduled_mission_nerve_event_name_mismatch")
        for key, expected in (
            ("workspace_id", value["workspace_id"]),
            ("brand_id", value["brand_id"]),
            ("correlation_id", value["correlation_id"]),
        ):
            if nerve.get(key) not in (None, expected):
                raise ValueError(f"scheduled_mission_nerve_{key}_mismatch")

    governance = value.get("governance")
    expected_governance = {
        "advisory_only": True,
        "mission_admission_required": True,
        "external_actions_authorized": False,
        "publishing_must_use_existing_action_kernel": True,
    }
    if governance != expected_governance:
        raise ValueError("scheduled_mission_governance_contract_invalid")

    expected_key = f"scheduled-content:{value['automation_job_idempotency_key']}"
    if value["idempotency_key"] != expected_key:
        raise ValueError("scheduled_mission_idempotency_key_mismatch")
    identity = f"{workspace}|{expected_key}"
    if value["request_id"] != str(uuid.uuid5(_REQUEST_NAMESPACE, identity)):
        raise ValueError("scheduled_mission_request_id_mismatch")
    if value["correlation_id"] != str(uuid.uuid5(_REQUEST_NAMESPACE, f"correlation|{identity}")):
        raise ValueError("scheduled_mission_correlation_id_mismatch")

    fingerprint = value.pop("request_fingerprint")
    if not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
        raise ValueError("scheduled_mission_fingerprint_invalid")
    if _canonical_sha256(value) != fingerprint:
        raise ValueError("scheduled_mission_fingerprint_mismatch")
    value["request_fingerprint"] = fingerprint
    return value


def build_manual_mission_request(
    *, workspace_id: str, brand_id: str, platform: str,
    objective: str, expected_outcome: str, request_nonce: str,
    publication_intent: bool = False,
) -> dict[str, Any]:
    """Build a unique manual Director intake envelope; no publishing job is created."""
    workspace = str(workspace_id or "").strip()
    brand = str(brand_id or "").strip()
    target_platform = str(platform or "").strip().lower()
    nonce = str(request_nonce or "").strip()
    if not isinstance(publication_intent, bool):
        raise ValueError("manual_mission_publication_intent_invalid")
    if not workspace or workspace.lower() in _INVALID_WORKSPACE_IDS:
        raise ValueError("manual_mission_workspace_required")
    if not brand or len(brand) > 128 or len(workspace) > 128:
        raise ValueError("manual_mission_brand_invalid")
    if not target_platform or len(target_platform) > 40:
        raise ValueError("manual_mission_platform_invalid")
    try:
        nonce_uuid = uuid.UUID(nonce)
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError("manual_mission_nonce_invalid") from exc
    request_id = str(nonce_uuid)
    correlation_id = str(uuid.uuid5(_REQUEST_NAMESPACE, f"manual-correlation|{workspace}|{request_id}"))
    request = {
        "schema_version": REQUEST_SCHEMA,
        "request_id": request_id,
        "workspace_id": workspace,
        "brand_id": brand,
        "idempotency_key": f"manual-content:{request_id}",
        "correlation_id": correlation_id,
        "trigger_source": "manual",
        "publication_intent": publication_intent,
        "platform": target_platform,
        "objective": str(objective or "").strip()[:4000],
        "expected_outcome": str(expected_outcome or "").strip()[:4000],
        "governance": {
            "advisory_only": True,
            "mission_admission_required": True,
            "external_actions_authorized": False,
            "publishing_must_use_existing_action_kernel": True,
        },
    }
    request["request_fingerprint"] = _canonical_sha256(request)
    validate_manual_mission_request(request)
    return request


def validate_manual_mission_request(request: Mapping[str, Any]) -> dict[str, Any]:
    """Validate manual intake without scheduled-job or scheduled-slot identity."""
    if not isinstance(request, Mapping):
        raise ValueError("manual_mission_request_must_be_object")
    value = dict(request)
    if value.get("schema_version") != REQUEST_SCHEMA or value.get("trigger_source") != "manual":
        raise ValueError("manual_mission_source_invalid")
    for key in ("request_id", "workspace_id", "brand_id", "idempotency_key",
                "correlation_id", "platform", "objective", "expected_outcome",
                "request_fingerprint"):
        item = value.get(key)
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"manual_mission_{key}_required")
    workspace = value["workspace_id"].strip()
    if workspace.lower() in _INVALID_WORKSPACE_IDS or len(workspace) > 128:
        raise ValueError("manual_mission_workspace_invalid")
    if len(value["brand_id"]) > 128 or len(value["platform"]) > 40:
        raise ValueError("manual_mission_identity_too_long")
    if not isinstance(value.get("publication_intent"), bool):
        raise ValueError("manual_mission_publication_intent_invalid")
    try:
        request_uuid = uuid.UUID(value["request_id"])
        correlation_uuid = uuid.UUID(value["correlation_id"])
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError("manual_mission_uuid_invalid") from exc
    if str(request_uuid) != value["request_id"]:
        raise ValueError("manual_mission_request_id_invalid")
    if value["idempotency_key"] != f"manual-content:{request_uuid}":
        raise ValueError("manual_mission_idempotency_key_mismatch")
    expected_correlation = str(uuid.uuid5(
        _REQUEST_NAMESPACE, f"manual-correlation|{workspace}|{request_uuid}"
    ))
    if str(correlation_uuid) != expected_correlation:
        raise ValueError("manual_mission_correlation_id_mismatch")
    for key in ("objective", "expected_outcome"):
        if not value[key].strip() or len(value[key]) > 4000:
            raise ValueError(f"manual_mission_{key}_invalid")
    governance = {
        "advisory_only": True,
        "mission_admission_required": True,
        "external_actions_authorized": False,
        "publishing_must_use_existing_action_kernel": True,
    }
    if value.get("governance") != governance:
        raise ValueError("manual_mission_governance_contract_invalid")
    nerve = value.pop("_nerve", None)
    if nerve is not None:
        if not isinstance(nerve, dict):
            raise ValueError("manual_mission_nerve_envelope_invalid")
        if nerve.get("event_name") not in (None, "director.scheduled_content_mission.requested"):
            raise ValueError("manual_mission_nerve_event_name_mismatch")
        for key, expected in (
            ("workspace_id", value["workspace_id"]),
            ("brand_id", value["brand_id"]),
            ("correlation_id", value["correlation_id"]),
        ):
            if nerve.get(key) not in (None, expected):
                raise ValueError(f"manual_mission_nerve_{key}_mismatch")
    fingerprint = value.pop("request_fingerprint")
    if not re.fullmatch(r"[0-9a-f]{64}", fingerprint) or _canonical_sha256(value) != fingerprint:
        raise ValueError("manual_mission_fingerprint_invalid")
    value["request_fingerprint"] = fingerprint
    return value


def validate_director_mission_request(request: Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(request, Mapping) and request.get("trigger_source") == "manual":
        return validate_manual_mission_request(request)
    return validate_scheduled_mission_request(request)


__all__ = [
    "REQUEST_SCHEMA",
    "build_scheduled_mission_request",
    "build_manual_mission_request",
    "derive_manual_request_nonce",
    "validate_scheduled_mission_request",
    "validate_manual_mission_request",
    "validate_director_mission_request",
]
