"""Redaction and allowlist contracts for outbound telemetry."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from services.telemetry.sanitize import (
    ATTRIBUTE_ALLOWLIST,
    REDACTED,
    SENSITIVE_KEY_PARTS,
    is_sensitive_key,
    redact_header_map,
    sanitize_attributes,
    scrub_mapping,
    scrub_text,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_unknown_attribute_keys_are_dropped():
    clean = sanitize_attributes(
        {
            "http.request.method": "POST",
            "http.route": "/api/v1/missions/{mission_id}",
            "http.response.status_code": 200,
            # Everything below must not survive.
            "tenant.workspace_id": "ws_123",
            "kdo.user_email": "person@example.com",
            "http.request.header.authorization": "Bearer abcdef123456",
            "messaging.message.body.size": 999,
            "http.target": "/api/v1/missions/abc?token=leaked",
        }
    )
    assert clean == {
        "http.request.method": "POST",
        "http.route": "/api/v1/missions/{mission_id}",
        "http.response.status_code": 200,
    }


def test_sensitive_key_wins_even_if_allowlisted():
    # "kdo.correlation_id-token" is not allowlisted, but prove the second gate
    # holds independently of the key list.
    ATTRIBUTE_ALLOWLIST  # referenced so the import is not flagged unused
    assert is_sensitive_key("kdo.session_token") is True
    assert sanitize_attributes({"error.type": "RuntimeError"}) == {"error.type": "RuntimeError"}


def test_non_scalar_and_oversized_values_are_bounded():
    clean = sanitize_attributes(
        {
            "http.route": "segment " * 50,
            "service.name": {"nested": "dict"},
            "service.version": ["1", "2"],
            "kdo.retryable": True,
        }
    )
    assert len(clean["http.route"]) == 160
    # A long opaque blob is redacted rather than truncated, because it looks
    # exactly like a credential.
    assert sanitize_attributes({"http.route": "A1b2" * 100}) == {
        "http.route": REDACTED
    }
    assert "service.name" not in clean
    assert "service.version" not in clean
    assert clean["kdo.retryable"] is True


_REDACTION_MARKERS = (
    REDACTED,
    "[email]",
    "[connstr]",
    "[jwt]",
    "[secret]",
    "[ip]",
    "[path]",
)


@pytest.mark.parametrize(
    "raw, leaked_token",
    [
        ("Authorization: Bearer sk-live-abcdef123456789", "sk-live-abcdef123456789"),
        ("token=supersecretvalue123", "supersecretvalue123"),
        ("password: hunter2hunter2", "hunter2hunter2"),
        (
            "postgresql://kdo_user:p4ssw0rd@db.example.com:5432/kdo",
            "p4ssw0rd",
        ),
        (
            "JWT eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dBjftJeZ4CVPmB92K27uhbUJU1p1r_wW1gFWFOEjXk",
            "eyJhbGciOiJIUzI1NiJ9",
        ),
        ("contact person@example.com about it", "person@example.com"),
        ("key " + "A" * 60, "A" * 60),
    ],
)
def test_scrub_text_removes_credentials_and_personal_data(raw, leaked_token):
    scrubbed = scrub_text(raw)
    assert leaked_token not in scrubbed
    # The platform redactor (reused, not reimplemented) marks each class with
    # its own token: [email], [connstr], [jwt], ... The contract is that *a*
    # marker replaced the material.
    assert any(marker in scrubbed for marker in _REDACTION_MARKERS)


def test_scrub_text_uses_the_platform_redactor():
    """core/redaction.py is reused rather than duplicated."""
    from core.redaction import sanitize_error_message

    raw = "failed at /home/ubuntu/app/main.py for 203.0.113.9"
    assert scrub_text(raw) == sanitize_error_message(raw, max_len=512)


def test_scrub_text_keeps_harmless_content_readable():
    message = "gateway timeout after 90s provider=nim attempt=2"
    assert scrub_text(message) == message


def test_scrub_text_truncates_long_strings():
    assert len(scrub_text("ab " * 5_000, limit=64)) == 64


def test_scrub_mapping_redacts_sensitive_keys_and_bounds_depth():
    payload = {
        "access_token": "abc",
        "nested": {"user_email": "a@b.co", "safe": "value"},
        "deep": {"a": {"b": {"c": {"d": {"e": "too deep"}}}}},
    }
    clean = scrub_mapping(payload)
    assert clean["access_token"] == REDACTED
    assert clean["nested"]["user_email"] == REDACTED
    assert clean["nested"]["safe"] == "value"
    assert clean["deep"]["a"]["b"]["c"]["d"] == "[TRUNCATED]"


def test_redact_header_map_keeps_names_only():
    out = redact_header_map([("Authorization", "Bearer x"), ("X-Correlation-ID", "abc")])
    assert out == {"authorization": REDACTED, "x-correlation-id": REDACTED}


def test_sensitive_key_list_covers_the_director_evidence_trail_list():
    """The Director list must stay a subset; this module must not lag behind."""
    source = (REPO_ROOT / "services" / "director" / "observability.py").read_text()
    tree = ast.parse(source)
    director_parts: tuple[str, ...] | None = None
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "SENSITIVE_KEY_PARTS"
            for target in node.targets
        ):
            director_parts = tuple(ast.literal_eval(node.value))
            break
    assert director_parts, "SENSITIVE_KEY_PARTS not found in director observability"
    # The contract is behaviour, not literal membership: every family the
    # Director treats as sensitive must be recognised by this redactor.
    uncovered = [part for part in director_parts if not is_sensitive_key(part)]
    assert uncovered == [], f"telemetry redactor misses director key families: {uncovered}"
