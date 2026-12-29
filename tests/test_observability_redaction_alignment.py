"""The two sensitive-key lists must not drift apart.

``services/telemetry/sanitize.py`` deliberately keeps its own tuple rather than
importing ``services/director/observability.py``: telemetry must keep redacting
even if the Director module cannot be imported. The cost of that independence is
drift, and the file already claims to be "a superset of
services/director/observability.py::SENSITIVE_KEY_PARTS".

This test enforces the claim. If someone adds a sensitive marker to the Director
list, telemetry must gain it too, or a key that the Director treats as secret
would be exported in a span attribute.
"""

from __future__ import annotations

from services.director.observability import SENSITIVE_KEY_PARTS as DIRECTOR_KEYS
from services.telemetry.sanitize import SENSITIVE_KEY_PARTS as TELEMETRY_KEYS


def test_telemetry_sensitive_keys_cover_the_director_list():
    missing = sorted(set(DIRECTOR_KEYS) - set(TELEMETRY_KEYS))
    assert missing == [], (
        "services/telemetry/sanitize.py must stay a superset of the Director "
        f"sensitive-key list; missing: {missing}"
    )


def test_sensitive_key_lists_are_lowercase_substring_markers():
    """Both lists are matched as substrings against lowercased keys."""
    for keys in (DIRECTOR_KEYS, TELEMETRY_KEYS):
        for key in keys:
            assert key == key.lower(), key
            assert key.strip() == key and key, key
