#!/usr/bin/env python3
"""Generate a one-time Ed25519 key pair for the dedicated KDO Engineering Worker.

Run locally in a trusted terminal. Store PRIVATE_KEY_B64 only as a Render
secret. Submit PUBLIC_JWK_JSON to the owner/admin activation panel. Never commit
or paste the private key into ChatGPT, Git, logs, tickets, or the browser UI.
"""
from __future__ import annotations

import base64
import json

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def b64u(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def main() -> None:
    private = Ed25519PrivateKey.generate()
    seed = private.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public = private.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    jwk = {"kty": "OKP", "crv": "Ed25519", "x": b64u(public)}
    print("# SECRET: add this value only to the dedicated Render worker service.")
    print("KDO_ENGINEERING_WORKLOAD_PRIVATE_KEY_B64=" + b64u(seed))
    print("# PUBLIC: paste this JSON into Director > Strategy & Mission > Engineering Worker activation.")
    print("PUBLIC_JWK_JSON=" + json.dumps(jwk, separators=(",", ":")))


if __name__ == "__main__":
    main()
