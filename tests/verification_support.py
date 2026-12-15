"""Shared helpers for exercising the signed verification trust boundary."""
from __future__ import annotations

import base64
from typing import Any, Iterable

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from services.director.evidence_verification import (
    EvidenceRegistry,
    VerificationAuthority,
    VerificationRecord,
    build_evidence_record,
    sign_verification_record,
)


def keypair():
    private_key = Ed25519PrivateKey.generate()
    public_raw = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    public_key = base64.urlsafe_b64encode(public_raw).rstrip(b"=").decode("ascii")
    return private_key, public_key


def trusted_authority(
    verifier_id: str = "independent-reviewer",
) -> tuple[VerificationAuthority, Ed25519PrivateKey, str]:
    private_key, public_key = keypair()
    authority = VerificationAuthority(
        trusted_verifiers={verifier_id: public_key}
    )
    # Test-only handle so helpers can sign records for this authority.
    authority.test_private_key = private_key
    return authority, private_key, public_key


def sign(record: VerificationRecord, private_key: Ed25519PrivateKey) -> VerificationRecord:
    return sign_verification_record(record, private_key)


def issue(
    authority: VerificationAuthority,
    record: VerificationRecord,
    private_key: Ed25519PrivateKey,
) -> VerificationRecord:
    signed = sign(record, private_key)
    authority.issue(signed)
    return signed


def sign_with_authority_key(
    authority: VerificationAuthority, record: VerificationRecord
) -> VerificationRecord:
    private_key = getattr(authority, "test_private_key", None)
    if private_key is None:
        raise AssertionError("test authority has no signing key attached")
    return sign(record, private_key)


def issue_with_authority_key(
    authority: VerificationAuthority, record: VerificationRecord
) -> VerificationRecord:
    signed = sign_with_authority_key(authority, record)
    authority.issue(signed)
    return signed


def register_evidence(
    registry: EvidenceRegistry,
    refs: Iterable[str],
    *,
    workspace_id: str,
    mission_id: str,
    task_id: str,
    trust_class: str = "verified_primary",
) -> EvidenceRegistry:
    for ref in refs:
        registry.add_evidence(
            build_evidence_record(
                evidence_id=ref,
                workspace_id=workspace_id,
                mission_id=mission_id,
                task_id=task_id,
                source="test_trusted_source",
                source_type="test_fixture",
                content={"ref": ref},
                trust_class=trust_class,
            )
        )
    return registry


def attach_trusted_verification(
    runtime: Any,
    refs: Iterable[str],
    *,
    workspace_id: str,
    mission_id: str,
    task_id: str,
    verifier_id: str = "independent-reviewer",
) -> tuple[VerificationAuthority, Ed25519PrivateKey, EvidenceRegistry]:
    authority, private_key, _ = trusted_authority(verifier_id)
    registry = EvidenceRegistry(verification_authority=authority)
    register_evidence(
        registry,
        refs,
        workspace_id=workspace_id,
        mission_id=mission_id,
        task_id=task_id,
    )
    runtime.verification_authority = authority
    runtime.evidence_registry = registry
    return authority, private_key, registry
