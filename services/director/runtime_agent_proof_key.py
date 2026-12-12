"""Runtime-held Ed25519 proof key helpers for Director workload enrollment.

The private key is supplied only through a server-side secret. It is never
returned by this module or serialized into logs/API responses.
"""
from __future__ import annotations

import base64
import json
import os
import re
import secrets
import time
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def _b64u(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def load_runtime_director_proof_key() -> tuple[Ed25519PrivateKey, dict[str, str]]:
    """Load a raw 32-byte Ed25519 seed encoded as unpadded base64url."""
    encoded = os.getenv("KDO_DIRECTOR_AGENT_PROOF_KEY_B64", "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", encoded):
        raise RuntimeError("director_runtime_proof_key_missing_or_invalid")
    try:
        raw = base64.b64decode(
            encoded.encode("ascii") + b"=" * ((4 - len(encoded) % 4) % 4),
            altchars=b"-_",
            validate=True,
        )
    except (UnicodeEncodeError, ValueError) as exc:
        raise RuntimeError("director_runtime_proof_key_invalid_encoding") from exc
    if len(raw) != 32:
        raise RuntimeError("director_runtime_proof_key_invalid_length")
    private_key = Ed25519PrivateKey.from_private_bytes(raw)
    public_raw = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return private_key, {"kty": "OKP", "crv": "Ed25519", "x": _b64u(public_raw)}


def create_runtime_possession_proof(
    private_key: Ed25519PrivateKey,
    public_jwk: dict[str, str],
    *,
    nonce: str,
    target_uri: str,
) -> str:
    """Create a one-time RFC 9449-style DPoP proof for workload token issuance."""
    header = {"typ": "dpop+jwt", "alg": "EdDSA", "jwk": public_jwk}
    claims: dict[str, Any] = {
        "htm": "POST",
        "htu": target_uri,
        "iat": int(time.time()),
        "jti": secrets.token_urlsafe(24),
        "nonce": nonce,
    }
    left = _b64u(json.dumps(header, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    right = _b64u(json.dumps(claims, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{left}.{right}".encode("ascii")
    return f"{left}.{right}.{_b64u(private_key.sign(signing_input))}"
