"""Isolated signing-key loader for the native KDO Verification Engine.

This module is imported only by the verifier workload. Director receives the
derived public key, never this provider or its private key. It does not generate,
persist, print, or rotate keys; secret delivery and rotation are operator-owned.
"""
from __future__ import annotations

import base64
import binascii
import os
from dataclasses import dataclass, field
from typing import Mapping

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


class VerificationSigningKeyUnavailable(RuntimeError):
    """The isolated verifier signing key is absent or invalid."""


@dataclass(frozen=True)
class VerificationSigningKey:
    verifier_id: str
    key_id: str
    private_key: Ed25519PrivateKey = field(repr=False)

    def public_key_b64url(self) -> str:
        raw = self.private_key.public_key().public_bytes(
            serialization.Encoding.Raw,
            serialization.PublicFormat.Raw,
        )
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


class EnvironmentVerificationSigningKeyProvider:
    """Load exactly one Ed25519 seed from the verifier process environment."""

    VERIFIER_ID_ENV = "KDO_VERIFICATION_VERIFIER_ID"
    KEY_ID_ENV = "KDO_VERIFICATION_SIGNING_KEY_ID"
    PRIVATE_KEY_ENV = "KDO_VERIFICATION_SIGNING_PRIVATE_KEY_B64"

    @classmethod
    def from_environment(
        cls, environ: Mapping[str, str] | None = None
    ) -> VerificationSigningKey:
        source = os.environ if environ is None else environ
        verifier_id = str(source.get(cls.VERIFIER_ID_ENV, "") or "").strip()
        key_id = str(source.get(cls.KEY_ID_ENV, "") or "").strip()
        encoded = str(source.get(cls.PRIVATE_KEY_ENV, "") or "").strip()
        if not verifier_id or not key_id or not encoded:
            raise VerificationSigningKeyUnavailable(
                "isolated_verifier_signing_configuration_incomplete"
            )
        if verifier_id != key_id:
            raise VerificationSigningKeyUnavailable(
                "verifier_identity_must_match_signing_key_id"
            )
        try:
            seed = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise VerificationSigningKeyUnavailable(
                "verifier_private_key_encoding_invalid"
            ) from exc
        if len(seed) != 32:
            raise VerificationSigningKeyUnavailable(
                "verifier_private_key_must_be_32_byte_ed25519_seed"
            )
        try:
            private_key = Ed25519PrivateKey.from_private_bytes(seed)
        except (TypeError, ValueError) as exc:
            raise VerificationSigningKeyUnavailable(
                "verifier_private_key_invalid"
            ) from exc
        return VerificationSigningKey(
            verifier_id=verifier_id,
            key_id=key_id,
            private_key=private_key,
        )


__all__ = [
    "EnvironmentVerificationSigningKeyProvider",
    "VerificationSigningKey",
    "VerificationSigningKeyUnavailable",
]
