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
    assert scopes == ("verification:request",)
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


@pytest.mark.asyncio
async def test_workload_credential_provider_reuses_workspace_client_and_exact_scope():
    from services.director.native_verification_client import (
        DirectorWorkloadVerificationCredentialProvider,
    )

    created = []
    class WorkloadClient:
        def __init__(self, workspace):
            self.workspace = workspace
        def verification_headers(self, **kwargs):
            assert kwargs["workspace_id"] == self.workspace
            return {"Authorization": "Bearer token", "DPoP": "proof"}

    def factory(*, workspace_id):
        created.append(workspace_id)
        return WorkloadClient(workspace_id)

    provider = DirectorWorkloadVerificationCredentialProvider(client_factory=factory)
    headers = await provider.headers(
        method="POST",
        url="https://kdo.example/internal/verification/workspaces/ws-1/missions/m-1/tasks/t-1",
        workspace_id="ws-1",
        scopes=("verification:request",),
    )
    again = await provider.headers(
        method="GET",
        url="https://kdo.example/internal/verification/workspaces/ws-1/missions/m-1/tasks/t-1/v-1",
        workspace_id="ws-1",
        scopes=("verification:read",),
    )

    assert headers["Authorization"] == "Bearer token"
    assert again["DPoP"] == "proof"
    assert created == ["ws-1"]


@pytest.mark.asyncio
async def test_workload_credential_provider_rejects_combined_or_unrelated_scopes():
    from services.director.native_verification_client import (
        DirectorWorkloadVerificationCredentialProvider,
    )

    provider = DirectorWorkloadVerificationCredentialProvider(
        client_factory=lambda **kwargs: pytest.fail("client must not be created")
    )
    with pytest.raises(VerificationClientError, match="verification_scope_invalid"):
        await provider.headers(
            method="POST",
            url="https://kdo.example/internal/verification/workspaces/ws-1/missions/m-1/tasks/t-1",
            workspace_id="ws-1",
            scopes=("verification:request", "director:publish_handoff"),
        )


@pytest.mark.asyncio
async def test_in_process_builder_derives_only_public_verifier_trust_and_uses_asgi_transport():
    from types import SimpleNamespace
    from fastapi import FastAPI
    from services.director.native_verification_client import (
        build_in_process_native_verification_client,
    )
    from services.verification.key_provider import VerificationSigningKey

    private_key = Ed25519PrivateKey.from_private_bytes(b"v" * 32)
    signing_key = VerificationSigningKey(
        verifier_id="native-verifier",
        key_id="native-verifier",
        private_key=private_key,
    )
    components = SimpleNamespace(signing_key=signing_key)
    authority, client = build_in_process_native_verification_client(
        FastAPI(),
        verification_components=components,
        base_url="https://kdo.example",
        credential_provider=Credentials(),
    )
    try:
        assert authority.trusted_verifier_ids == ("native-verifier",)
        assert client.expected_verifier_id == "native-verifier"
        assert client.base_url == "https://kdo.example"
        assert client._http is not None
        assert client._http.base_url.host == "kdo.example"
    finally:
        await client._http.aclose()


def test_in_process_builder_rejects_an_untrusted_explicit_authority():
    from types import SimpleNamespace
    from fastapi import FastAPI
    from services.director.native_verification_client import (
        build_in_process_native_verification_client,
    )
    from services.verification.key_provider import VerificationSigningKey

    private_key = Ed25519PrivateKey.from_private_bytes(b"v" * 32)
    signing_key = VerificationSigningKey(
        verifier_id="native-verifier",
        key_id="native-verifier",
        private_key=private_key,
    )
    authority = VerificationAuthority(trusted_verifiers={"other-verifier": private_key.public_key()})
    with pytest.raises(ValueError, match="in_process_verifier_not_in_director_trust_set"):
        build_in_process_native_verification_client(
            FastAPI(),
            verification_components=SimpleNamespace(signing_key=signing_key),
            base_url="https://kdo.example",
            authority=authority,
            credential_provider=Credentials(),
        )
