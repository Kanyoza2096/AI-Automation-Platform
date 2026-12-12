from __future__ import annotations

import base64
import json

import pytest
from urllib.error import HTTPError
from io import BytesIO
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from services.kdo_engineering_workload_identity_client import (
    EngineeringWorkerWorkloadClient,
    EngineeringWorkloadAuthenticationError,
)


def _private_key_secret():
    private = Ed25519PrivateKey.generate()
    raw = private.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return private, base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def test_client_builds_registered_public_jwk_and_dpop_proof():
    private, secret = _private_key_secret()
    client = EngineeringWorkerWorkloadClient(
        origin="https://kdo.example.test",
        workspace_id="workspace-a",
        agent_id="agent-worker-a",
        worker_id="kdo-engineering-worker-primary-01",
        private_key_b64=secret,
    )
    proof = client._proof(
        method="POST",
        uri="https://kdo.example.test/director/workload/token",
        nonce="one-time-nonce",
    )
    header_part, claims_part, signature_part = proof.split(".")
    decode = lambda part: base64.urlsafe_b64decode(part + "=" * ((4 - len(part) % 4) % 4))
    header = json.loads(decode(header_part))
    claims = json.loads(decode(claims_part))
    private.public_key().verify(decode(signature_part), f"{header_part}.{claims_part}".encode())
    assert header["typ"] == "dpop+jwt"
    assert header["alg"] == "EdDSA"
    assert header["jwk"] == client.public_jwk
    assert claims["htm"] == "POST"
    assert claims["htu"] == "https://kdo.example.test/director/workload/token"
    assert claims["nonce"] == "one-time-nonce"
    assert claims["jti"]


def test_client_performs_nonce_token_and_resource_proof_exchange():
    _, secret = _private_key_secret()
    client = EngineeringWorkerWorkloadClient(
        origin="https://kdo.example.test",
        workspace_id="workspace-a",
        agent_id="agent-worker-a",
        worker_id="kdo-engineering-worker-primary-01",
        private_key_b64=secret,
    )
    calls = []
    def fake_post(path, body, *, authorization=None, proof=None):
        calls.append((path, dict(body), authorization, proof))
        if path == "/director/workload/nonce":
            return {"nonce": "issuance-nonce", "token_endpoint_uri": "https://kdo.example.test/director/workload/token"}
        if path == "/director/workload/token":
            assert body["requested_scopes"] == ["engineering:execute_build"]
            assert body["possession_proof"]
            return {"access_token": "signed.jwt.token", "token_type": "DPoP", "expires_in": 300}
        if path == "/director/workload/resource-nonce":
            assert authorization == "DPoP signed.jwt.token"
            return {"nonce": "resource-nonce"}
        if path == "/director/workload/engineering/authorize":
            assert authorization == "DPoP signed.jwt.token"
            assert proof
            _, claims_part, _ = proof.split(".")
            decode = lambda part: base64.urlsafe_b64decode(part + "=" * ((4 - len(part) % 4) % 4))
            claims = json.loads(decode(claims_part))
            assert claims["ath"] == base64.urlsafe_b64encode(
                __import__("hashlib").sha256(b"signed.jwt.token").digest()
            ).rstrip(b"=").decode()
            return {
                "authorized": True, "agent_id": "agent-worker-a",
                "worker_id": "kdo-engineering-worker-primary-01",
                "workspace_id": "workspace-a", "action": "execute_build",
            }
        raise AssertionError(path)
    client._post = fake_post
    assert client.authorize(
        actor_id="agent-worker-a", action="execute_build",
        tenant_id="workspace-a", workspace_id="workspace-a",
    ) is True
    assert [call[0] for call in calls] == [
        "/director/workload/nonce", "/director/workload/token",
        "/director/workload/resource-nonce", "/director/workload/engineering/authorize",
    ]


def test_client_refuses_identity_or_scope_mismatch_before_network():
    _, secret = _private_key_secret()
    client = EngineeringWorkerWorkloadClient(
        origin="https://kdo.example.test",
        workspace_id="workspace-a",
        agent_id="agent-worker-a",
        worker_id="kdo-engineering-worker-primary-01",
        private_key_b64=secret,
    )
    client._access_token = lambda: pytest.fail("must not request a token")
    assert client.authorize(
        actor_id="different-agent", action="execute_build",
        tenant_id="workspace-a", workspace_id="workspace-a",
    ) is False
    assert client.authorize(
        actor_id="agent-worker-a", action="publish",
        tenant_id="workspace-a", workspace_id="workspace-a",
    ) is False


@pytest.mark.parametrize("origin", [
    "http://kdo.example.test",
    "https://kdo.example.test/path",
    "https://user:pass@kdo.example.test",
])
def test_client_requires_exact_https_origin(origin):
    _, secret = _private_key_secret()
    with pytest.raises(EngineeringWorkloadAuthenticationError):
        EngineeringWorkerWorkloadClient(
            origin=origin, workspace_id="workspace-a",
            agent_id="agent-worker-a",
            worker_id="kdo-engineering-worker-primary-01",
            private_key_b64=secret,
        )


@pytest.mark.parametrize(("detail", "expected"), [
    ("No active registered workload grant", "no_active_registered_workload_grant"),
    ("Registered workload session belongs to a different environment", "workload_environment_mismatch"),
    ("untrusted internal detail", ""),
])
def test_http_error_exposes_only_allowlisted_safe_detail(monkeypatch, detail, expected):
    _, secret = _private_key_secret()
    client = EngineeringWorkerWorkloadClient(
        origin="https://kdo.example.test",
        workspace_id="workspace-a",
        agent_id="agent-worker-a",
        worker_id="kdo-engineering-worker-primary-01",
        private_key_b64=secret,
    )
    error = HTTPError(
        "https://kdo.example.test/director/workload/nonce",
        403, "Forbidden", {}, BytesIO(json.dumps({"detail": detail}).encode()),
    )
    monkeypatch.setattr(
        "services.kdo_engineering_workload_identity_client.urlopen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(error),
    )
    with pytest.raises(EngineeringWorkloadAuthenticationError) as caught:
        client._post("/director/workload/nonce", {})
    assert expected in str(caught.value) if expected else "untrusted internal detail" not in str(caught.value)

def test_client_automatically_renews_only_after_expired_session_rejection():
    _, secret = _private_key_secret()
    client = EngineeringWorkerWorkloadClient(
        origin="https://kdo.example.test",
        workspace_id="workspace-a",
        agent_id="agent-worker-a",
        worker_id="kdo-engineering-worker-primary-01",
        private_key_b64=secret,
    )
    calls = []
    def fake_post(path, body, *, authorization=None, proof=None):
        calls.append((path, dict(body), authorization, proof))
        if path == "/director/workload/nonce" and sum(1 for c in calls if c[0] == path) == 1:
            raise EngineeringWorkloadAuthenticationError(
                "workload_endpoint_rejected:/director/workload/nonce:403:no_active_registered_workload_grant"
            )
        if path == "/director/workload/engineering/session-renewal-nonce":
            return {
                "nonce": "renewal-once",
                "purpose": "session_renewal",
                "renewal_endpoint_uri": "https://kdo.example.test/director/workload/engineering/session-renewal",
                "session_ttl_seconds": 28800,
            }
        if path == "/director/workload/engineering/session-renewal":
            assert body["possession_proof"]
            assert body["session_ttl_seconds"] == 28800
            return {
                "status": "active", "workspace_id": "workspace-a",
                "agent_id": "agent-worker-a",
                "worker_id": "kdo-engineering-worker-primary-01",
                "scope": ["engineering:execute_build"], "authority_added": False,
            }
        if path == "/director/workload/nonce":
            return {
                "nonce": "fresh-issuance",
                "token_endpoint_uri": "https://kdo.example.test/director/workload/token",
            }
        if path == "/director/workload/token":
            return {"access_token": "signed.jwt.token", "token_type": "DPoP", "expires_in": 300}
        if path == "/director/workload/resource-nonce":
            return {"nonce": "resource-nonce"}
        if path == "/director/workload/engineering/authorize":
            return {
                "authorized": True, "agent_id": "agent-worker-a",
                "worker_id": "kdo-engineering-worker-primary-01",
                "workspace_id": "workspace-a", "action": "execute_build",
            }
        raise AssertionError(path)
    client._post = fake_post
    assert client.authorize(
        actor_id="agent-worker-a", action="execute_build",
        tenant_id="workspace-a", workspace_id="workspace-a",
    ) is True
    paths = [call[0] for call in calls]
    assert paths.count("/director/workload/engineering/session-renewal-nonce") == 1
    assert paths.count("/director/workload/engineering/session-renewal") == 1
    assert paths.count("/director/workload/nonce") == 2


def test_client_does_not_renew_for_unrelated_authentication_failure():
    _, secret = _private_key_secret()
    client = EngineeringWorkerWorkloadClient(
        origin="https://kdo.example.test",
        workspace_id="workspace-a",
        agent_id="agent-worker-a",
        worker_id="kdo-engineering-worker-primary-01",
        private_key_b64=secret,
    )
    calls = []
    def fake_post(path, body, *, authorization=None, proof=None):
        calls.append(path)
        raise EngineeringWorkloadAuthenticationError(
            "workload_endpoint_rejected:/director/workload/nonce:401:untrusted"
        )
    client._post = fake_post
    with pytest.raises(EngineeringWorkloadAuthenticationError):
        client._access_token()
    assert calls == ["/director/workload/nonce"]

