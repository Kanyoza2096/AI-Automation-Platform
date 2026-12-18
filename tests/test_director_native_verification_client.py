import hashlib

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from services.director.evidence_verification import (
    VerificationAuthority,
    build_verification_record,
    sign_verification_record,
)
from services.director.native_verification_client import (
    DirectorNativeVerificationClient,
    VerificationClientError,
)


class Credentials:
    def __init__(self):
        self.calls = []

    async def headers(self, *, method, url, workspace_id, scopes):
        self.calls.append((method, url, workspace_id, scopes))
        return {
            "Authorization": "Bearer short-lived-token",
            "DPoP": "signed-request-proof",
        }


class Response:
    status_code = 201

    def __init__(self, body):
        self.body = body

    def json(self):
        return self.body


class Transport:
    def __init__(self, body):
        self.body = body
        self.calls = []

    async def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return Response(self.body)


def signed_record():
    key = Ed25519PrivateKey.generate()
    unsigned = build_verification_record(
        verification_id="verify-1",
        workspace_id="ws-1",
        mission_id="mission-1",
        task_id="task-1",
        verifier_id="native-verifier",
        producer_id="content-worker",
        method="independent-review-v1",
        independent=True,
        evidence_refs=("kdo.testing.evidence:ev-1",),
        checked_evidence_hashes=(
            "sha256:" + hashlib.sha256(b"evidence").hexdigest(),
        ),
        result="UNCERTAIN",
        reason="Insufficient independent evidence for a conclusive result.",
    )
    record = sign_verification_record(
        unsigned, key, signer_key_id="native-verifier"
    )
    authority = VerificationAuthority(
        trusted_verifiers={"native-verifier": key.public_key()}
    )
    return record, authority


@pytest.mark.asyncio
async def test_request_verification_uses_narrow_scopes_dpop_and_idempotency():
    record, authority = signed_record()
    credentials, transport = Credentials(), Transport(record.to_dict())
    client = DirectorNativeVerificationClient(
        base_url="https://verifier.internal",
        credential_provider=credentials,
        authority=authority,
        expected_verifier_id="native-verifier",
        http_client=transport,
    )

    result = await client.request_verification(
        workspace_id="ws-1", mission_id="mission-1",
        task_id="task-1", verification_id="verify-1",
    )

    assert result == record
    method, url, workspace, scopes = credentials.calls[0]
    assert method == "POST"
    assert workspace == "ws-1"
    assert scopes == ("verification:read", "verification:request")
    sent_method, sent_url, options = transport.calls[0]
    assert sent_method == "POST"
    assert options["headers"]["DPoP"] == "signed-request-proof"
    assert options["headers"]["Idempotency-Key"] == "verify-1"
    assert options["json"] == {"verification_id": "verify-1"}
    assert options["timeout"] == 8.0


@pytest.mark.asyncio
async def test_client_rejects_tampered_or_wrong_workspace_record():
    record, authority = signed_record()
    payload = record.to_dict()
    payload["reason"] = "changed after signing"
    client = DirectorNativeVerificationClient(
        base_url="https://verifier.internal",
        credential_provider=Credentials(),
        authority=authority,
        expected_verifier_id="native-verifier",
        http_client=Transport(payload),
    )
    with pytest.raises(VerificationClientError, match="verification_record_untrusted"):
        await client.request_verification(
            workspace_id="ws-1", mission_id="mission-1",
            task_id="task-1", verification_id="verify-1",
        )


@pytest.mark.asyncio
async def test_client_rejects_untrusted_signer_and_cross_task_record():
    record, authority = signed_record()
    payload = record.to_dict()
    payload["task_id"] = "other-task"
    client = DirectorNativeVerificationClient(
        base_url="https://verifier.internal",
        credential_provider=Credentials(),
        authority=authority,
        expected_verifier_id="native-verifier",
        http_client=Transport(payload),
    )
    with pytest.raises(VerificationClientError):
        await client.request_verification(
            workspace_id="ws-1", mission_id="mission-1",
            task_id="task-1", verification_id="verify-1",
        )


@pytest.mark.asyncio
async def test_client_fails_closed_without_bearer_and_dpop_headers():
    class NoProof:
        async def headers(self, **kwargs):
            return {"Authorization": "Bearer token"}

    record, authority = signed_record()
    client = DirectorNativeVerificationClient(
        base_url="https://verifier.internal",
        credential_provider=NoProof(),
        authority=authority,
        expected_verifier_id="native-verifier",
        http_client=Transport(record.to_dict()),
    )
    with pytest.raises(VerificationClientError, match="verification_credentials_unavailable"):
        await client.request_verification(
            workspace_id="ws-1", mission_id="mission-1",
            task_id="task-1", verification_id="verify-1",
        )


def test_client_rejects_non_https_origin_and_unsafe_timeout():
    record, authority = signed_record()
    kwargs = dict(
        credential_provider=Credentials(), authority=authority,
        expected_verifier_id="native-verifier",
    )
    with pytest.raises(ValueError):
        DirectorNativeVerificationClient(base_url="http://verifier.internal", **kwargs)
    with pytest.raises(ValueError):
        DirectorNativeVerificationClient(
            base_url="https://verifier.internal", timeout_seconds=60, **kwargs
        )
