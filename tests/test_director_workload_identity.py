from __future__ import annotations

import hashlib
import json
import time
from threading import Lock

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from core.director_workload_identity import (
    DPoPVerifier,
    RedisDPoPReplayStore,
    VerifiedWorkloadPrincipal,
    WorkloadGrant,
    WorkloadIdentityError,
    WorkloadReplayStoreUnavailable,
    WorkloadTokenIssuer,
    WorkloadTokenVerifier,
    _b64u_encode,
    _jws_signing_input,
    issue_dpop_nonce,
    WorkloadKeyPossessionVerifier,
    public_jwk_thumbprint,
)


class FakeKeyProvider:
    def __init__(self):
        self.private = Ed25519PrivateKey.generate()
        self.public = self.private.public_key()

    def signing_key(self, kid):
        if kid != "workload-key-1":
            raise KeyError(kid)
        return self.private

    def verification_key(self, kid):
        if kid != "workload-key-1":
            raise KeyError(kid)
        return self.public


class FakeGrantResolver:
    def __init__(self, grant):
        self.grant = grant
        self.calls = []

    def resolve_active_grant(self, **kwargs):
        self.calls.append(kwargs)
        return self.grant


class MemoryReplayStore:
    """Atomic test double; production must use RedisDPoPReplayStore or equivalent."""

    def __init__(self):
        self.nonces = set()
        self.proofs = set()
        self.lock = Lock()

    def issue_nonce(self, *, key_thumbprint, session_id, purpose, nonce, ttl_seconds):
        with self.lock:
            binding = (key_thumbprint, session_id, purpose, nonce)
            if binding in self.nonces:
                return False
            self.nonces.add(binding)
            return True

    def consume_nonce_and_claim_proof(
        self, *, key_thumbprint, session_id, purpose, nonce, proof_jti, ttl_seconds
    ):
        with self.lock:
            binding = (key_thumbprint, session_id, purpose, nonce)
            proof = (key_thumbprint, session_id, purpose, proof_jti)
            if binding not in self.nonces or proof in self.proofs:
                return False
            self.nonces.remove(binding)
            self.proofs.add(proof)
            return True


@pytest.fixture
def clock():
    return [1_800_000_000]


@pytest.fixture
def keys():
    return FakeKeyProvider()


@pytest.fixture
def dpop_key():
    private = Ed25519PrivateKey.generate()
    raw = private.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    jwk = {"kty": "OKP", "crv": "Ed25519", "x": _b64u_encode(raw)}
    return private, jwk


@pytest.fixture
def grant(dpop_key):
    private, jwk = dpop_key
    return WorkloadGrant(
        workspace_id="ws-alpha",
        agent_id="agent-director",
        session_id="session-123",
        environment="production",
        key_thumbprint=public_jwk_thumbprint(jwk),
        agent_status="active",
        session_status="active",
        granted_scopes=frozenset({"director:read", "director:dispatch"}),
    )


@pytest.fixture
def issuer(keys, grant, clock):
    resolver = FakeGrantResolver(grant)
    replay_store = MemoryReplayStore()
    return WorkloadTokenIssuer(
        issuer="https://identity.kdo.internal",
        audience="kdo-director-api",
        key_id="workload-key-1",
        key_provider=keys,
        grant_resolver=resolver,
        possession_verifier=WorkloadKeyPossessionVerifier(
            replay_store, clock=lambda: clock[0]
        ),
        token_endpoint_uri="https://identity.kdo.internal/v1/workload/token",
        token_lifetime_seconds=300,
        clock=lambda: clock[0],
    )


@pytest.fixture
def verifier(keys, clock):
    return WorkloadTokenVerifier(
        issuer="https://identity.kdo.internal",
        audience="kdo-director-api",
        key_provider=keys,
        clock=lambda: clock[0],
    )


def make_issuance_proof(private_key, jwk, *, nonce, iat=1_800_000_000, jti="issue-proof-1"):
    header = {"typ": "dpop+jwt", "alg": "EdDSA", "jwk": jwk}
    claims = {
        "htm": "POST",
        "htu": "https://identity.kdo.internal/v1/workload/token",
        "iat": iat,
        "jti": jti,
        "nonce": nonce,
    }
    signing_input = _jws_signing_input(header, claims)
    return signing_input.decode() + "." + _b64u_encode(private_key.sign(signing_input))


def issue_token(issuer, private_key, jwk, scopes=None):
    grant = issuer.grant_resolver.grant
    replay_store = issuer.possession_verifier.replay_store
    nonce = issue_dpop_nonce(
        replay_store,
        key_thumbprint=grant.key_thumbprint,
        session_id=grant.session_id,
        purpose="issuance",
    )
    proof = make_issuance_proof(
        private_key, jwk, nonce=nonce, iat=int(issuer.clock())
    )
    return issuer.issue(
        workspace_id="ws-alpha",
        agent_id="agent-director",
        public_jwk=jwk,
        requested_scopes={"director:read", "director:dispatch"} if scopes is None else scopes,
        possession_proof=proof,
    )


def make_dpop_proof(private_key, jwk, *, token, method="GET",
                    uri="https://api.kdo.internal/director/state",
                    nonce="nonce-test", jti="proof-1", iat=1_800_000_000):
    header = {"typ": "dpop+jwt", "alg": "EdDSA", "jwk": jwk}
    claims = {
        "htm": method,
        "htu": uri,
        "iat": iat,
        "jti": jti,
        "ath": _b64u_encode(hashlib.sha256(token.encode()).digest()),
        "nonce": nonce,
    }
    signing_input = _jws_signing_input(header, claims)
    return signing_input.decode() + "." + _b64u_encode(private_key.sign(signing_input))


def test_issuer_and_verifier_create_scoped_short_lived_agent_principal(
    issuer, verifier, dpop_key, grant
):
    private, jwk = dpop_key
    token = issue_token(issuer, private, jwk)
    principal = verifier.verify(token)

    assert principal.actor_type == "agent"
    assert principal.agent_id == "agent-director"
    assert principal.workspace_id == "ws-alpha"
    assert principal.session_id == "session-123"
    assert principal.scopes == frozenset({"director:read", "director:dispatch"})
    assert principal.expires_at - principal.issued_at == 300
    assert principal.confirmation_thumbprint == grant.key_thumbprint


def test_issuer_and_verifier_accept_registered_engineering_worker_scope(
    issuer, verifier, dpop_key, grant
):
    from core.director_workload_identity import WorkloadGrant

    private, jwk = dpop_key
    issuer.grant_resolver.grant = WorkloadGrant(
        workspace_id=grant.workspace_id, agent_id=grant.agent_id,
        session_id=grant.session_id, environment=grant.environment,
        key_thumbprint=grant.key_thumbprint, agent_status="active",
        session_status="active",
        granted_scopes=frozenset({"engineering:execute_build"}),
    )
    token = issue_token(issuer, private, jwk, {"engineering:execute_build"})
    principal = verifier.verify(token)
    assert principal.scopes == frozenset({"engineering:execute_build"})


def test_issuer_intersects_requested_scopes_with_registry_grants(
    keys, dpop_key, clock
):
    private, jwk = dpop_key
    grant = WorkloadGrant(
        workspace_id="ws-alpha",
        agent_id="agent-director",
        session_id="session-123",
        environment="production",
        key_thumbprint=public_jwk_thumbprint(jwk),
        agent_status="active",
        session_status="active",
        granted_scopes=frozenset({"director:read"}),
    )
    issuer = WorkloadTokenIssuer(
        issuer="https://identity.kdo.internal",
        audience="kdo-director-api",
        key_id="workload-key-1",
        key_provider=keys,
        grant_resolver=FakeGrantResolver(grant),
        possession_verifier=WorkloadKeyPossessionVerifier(
            MemoryReplayStore(), clock=lambda: clock[0]
        ),
        token_endpoint_uri="https://identity.kdo.internal/v1/workload/token",
        clock=lambda: clock[0],
    )
    token = issue_token(issuer, private, jwk)
    principal = WorkloadTokenVerifier(
        issuer="https://identity.kdo.internal",
        audience="kdo-director-api",
        key_provider=keys,
        clock=lambda: clock[0],
    ).verify(token)
    assert principal.scopes == frozenset({"director:read"})


@pytest.mark.parametrize(
    "requested",
    [
        {"director:execute"},
        {"director:read", "director:approve"},
        {"*"},
        set(),
    ],
)
def test_issuer_rejects_unapproved_or_empty_requested_scopes(issuer, dpop_key, requested):
    private, jwk = dpop_key
    with pytest.raises(WorkloadIdentityError):
        issue_token(issuer, private, jwk, requested)


def test_issuer_rejects_unregistered_public_key(issuer, keys, clock):
    other = Ed25519PrivateKey.generate()
    raw = other.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    jwk = {"kty": "OKP", "crv": "Ed25519", "x": _b64u_encode(raw)}
    with pytest.raises(WorkloadIdentityError, match="workload_binding_inactive_or_mismatched"):
        issue_token(issuer, other, jwk)


@pytest.mark.parametrize(
    "field,value",
    [
        ("agent_status", "suspended"),
        ("session_status", "revoked"),
        ("workspace_id", "ws-other"),
        ("agent_id", "agent-other"),
    ],
)
def test_issuer_rejects_inactive_or_mismatched_registry_binding(
    keys, dpop_key, clock, field, value
):
    private, jwk = dpop_key
    values = {
        "workspace_id": "ws-alpha",
        "agent_id": "agent-director",
        "session_id": "session-123",
        "environment": "production",
        "key_thumbprint": public_jwk_thumbprint(jwk),
        "agent_status": "active",
        "session_status": "active",
        "granted_scopes": frozenset({"director:read"}),
    }
    values[field] = value
    grant = WorkloadGrant(**values)
    issuer = WorkloadTokenIssuer(
        issuer="https://identity.kdo.internal",
        audience="kdo-director-api",
        key_id="workload-key-1",
        key_provider=keys,
        grant_resolver=FakeGrantResolver(grant),
        possession_verifier=WorkloadKeyPossessionVerifier(
            MemoryReplayStore(), clock=lambda: clock[0]
        ),
        token_endpoint_uri="https://identity.kdo.internal/v1/workload/token",
        clock=lambda: clock[0],
    )
    with pytest.raises(WorkloadIdentityError):
        issue_token(issuer, private, jwk)


def test_issuer_rejects_token_lifetime_above_five_minutes(keys, grant):
    with pytest.raises(ValueError):
        WorkloadTokenIssuer(
            issuer="https://identity.kdo.internal",
            audience="kdo-director-api",
            key_id="workload-key-1",
            key_provider=keys,
            grant_resolver=FakeGrantResolver(grant),
            possession_verifier=WorkloadKeyPossessionVerifier(MemoryReplayStore()),
            token_endpoint_uri="https://identity.kdo.internal/v1/workload/token",
            token_lifetime_seconds=301,
        )


def test_verifier_rejects_wrong_audience(issuer, keys, dpop_key, clock):
    private, jwk = dpop_key
    token = issue_token(issuer, private, jwk)
    wrong = WorkloadTokenVerifier(
        issuer="https://identity.kdo.internal",
        audience="another-api",
        key_provider=keys,
        clock=lambda: clock[0],
    )
    with pytest.raises(WorkloadIdentityError, match="issuer_or_audience"):
        wrong.verify(token)


def test_verifier_rejects_expired_token(issuer, verifier, dpop_key, clock):
    private, jwk = dpop_key
    token = issue_token(issuer, private, jwk)
    clock[0] += 301
    with pytest.raises(WorkloadIdentityError, match="not_current"):
        verifier.verify(token)


def test_verifier_rejects_tampered_signature(issuer, verifier, dpop_key):
    private, jwk = dpop_key
    token = issue_token(issuer, private, jwk)
    parts = token.split(".")
    parts[1] = _b64u_encode(json.dumps({"iss": "attacker"}).encode())
    with pytest.raises(WorkloadIdentityError, match="signature"):
        verifier.verify(".".join(parts))


def test_verifier_rejects_unknown_key_id(issuer, verifier, dpop_key):
    private, jwk = dpop_key
    token = issue_token(issuer, private, jwk)
    header, claims, _ = token.split(".")
    decoded_header = json.loads(__import__("base64").urlsafe_b64decode(header + "=="))
    decoded_header["kid"] = "unknown-key"
    changed_header = _b64u_encode(json.dumps(decoded_header).encode())
    with pytest.raises(Exception):
        verifier.verify(".".join((changed_header, claims, token.split(".")[2])))


def test_dpop_valid_proof_consumes_nonce_and_rejects_replay(
    issuer, verifier, dpop_key, clock
):
    private, jwk = dpop_key
    token = issue_token(issuer, private, jwk)
    principal = verifier.verify(token)
    store = MemoryReplayStore()
    nonce = issue_dpop_nonce(
        store,
        key_thumbprint=principal.confirmation_thumbprint,
        session_id=principal.session_id,
    )
    proof = make_dpop_proof(
        private, jwk, token=token, nonce=nonce, iat=clock[0]
    )
    dpop = DPoPVerifier(store, token_verifier=verifier, clock=lambda: clock[0])
    dpop.verify(
        access_token=token,
        principal=principal,
        proof=proof,
        method="GET",
        target_uri="https://api.kdo.internal/director/state",
    )
    with pytest.raises(WorkloadIdentityError, match="replayed"):
        dpop.verify(
            access_token=token,
            principal=principal,
            proof=proof,
            method="GET",
            target_uri="https://api.kdo.internal/director/state",
        )


@pytest.mark.parametrize(
    "kwargs,error",
    [
        ({"method": "POST"}, "method_mismatch"),
        ({"uri": "https://api.kdo.internal/director/other"}, "target_uri_mismatch"),
        ({"token_override": "other-token"}, "access_token_hash_mismatch"),
    ],
)
def test_dpop_rejects_wrong_request_binding(
    issuer, verifier, dpop_key, clock, kwargs, error
):
    private, jwk = dpop_key
    token = issue_token(issuer, private, jwk)
    principal = verifier.verify(token)
    store = MemoryReplayStore()
    nonce = issue_dpop_nonce(
        store,
        key_thumbprint=principal.confirmation_thumbprint,
        session_id=principal.session_id,
    )
    proof_token = kwargs.get("token_override", token)
    proof = make_dpop_proof(
        private,
        jwk,
        token=proof_token,
        method=kwargs.get("method", "GET"),
        uri=kwargs.get("uri", "https://api.kdo.internal/director/state"),
        nonce=nonce,
        iat=clock[0],
    )
    with pytest.raises(WorkloadIdentityError, match=error):
        DPoPVerifier(store, token_verifier=verifier, clock=lambda: clock[0]).verify(
            access_token=token,
            principal=principal,
            proof=proof,
            method="GET",
            target_uri="https://api.kdo.internal/director/state",
        )


def test_dpop_rejects_wrong_key_binding(issuer, verifier, dpop_key, clock):
    private, jwk = dpop_key
    token = issue_token(issuer, private, jwk)
    principal = verifier.verify(token)
    other_private = Ed25519PrivateKey.generate()
    other_raw = other_private.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    other_jwk = {"kty": "OKP", "crv": "Ed25519", "x": _b64u_encode(other_raw)}
    proof = make_dpop_proof(
        other_private, other_jwk, token=token, iat=clock[0]
    )
    with pytest.raises(WorkloadIdentityError, match="key_binding"):
        DPoPVerifier(MemoryReplayStore(), token_verifier=verifier, clock=lambda: clock[0]).verify(
            access_token=token,
            principal=principal,
            proof=proof,
            method="GET",
            target_uri="https://api.kdo.internal/director/state",
        )


def test_dpop_fails_closed_when_replay_store_is_unavailable(
    issuer, verifier, dpop_key, clock
):
    private, jwk = dpop_key
    token = issue_token(issuer, private, jwk)
    principal = verifier.verify(token)

    class BrokenStore:
        def consume_nonce_and_claim_proof(self, **kwargs):
            raise RuntimeError("redis unavailable")

    proof = make_dpop_proof(private, jwk, token=token, iat=clock[0])
    from core.director_workload_identity import WorkloadReplayStoreUnavailable

    with pytest.raises(WorkloadReplayStoreUnavailable):
        DPoPVerifier(BrokenStore(), token_verifier=verifier, clock=lambda: clock[0]).verify(
            access_token=token,
            principal=principal,
            proof=proof,
            method="GET",
            target_uri="https://api.kdo.internal/director/state",
        )


def test_dpop_rejects_principal_not_derived_from_the_supplied_access_token(
    issuer, verifier, dpop_key, clock
):
    from dataclasses import replace

    private, jwk = dpop_key
    token = issue_token(issuer, private, jwk)
    verified = verifier.verify(token)
    mismatched_principal = replace(verified, workspace_id="ws-other")
    proof = make_dpop_proof(private, jwk, token=token, iat=clock[0])
    with pytest.raises(WorkloadIdentityError, match="principal_token_mismatch"):
        DPoPVerifier(
            MemoryReplayStore(), token_verifier=verifier, clock=lambda: clock[0]
        ).verify(
            access_token=token,
            principal=mismatched_principal,
            proof=proof,
            method="GET",
            target_uri="https://api.kdo.internal/director/state",
        )


def test_issuer_rejects_missing_key_possession_proof(issuer, dpop_key):
    private, jwk = dpop_key
    with pytest.raises(WorkloadIdentityError, match="proof_required"):
        issuer.issue(
            workspace_id="ws-alpha",
            agent_id="agent-director",
            public_jwk=jwk,
            requested_scopes={"director:read"},
            possession_proof="",
        )


def test_issuer_rejects_replayed_key_possession_proof(issuer, dpop_key, clock):
    private, jwk = dpop_key
    grant = issuer.grant_resolver.grant
    nonce = issue_dpop_nonce(
        issuer.possession_verifier.replay_store,
        key_thumbprint=grant.key_thumbprint,
        session_id=grant.session_id,
        purpose="issuance",
    )
    proof = make_issuance_proof(private, jwk, nonce=nonce, iat=clock[0])
    args = {
        "workspace_id": "ws-alpha",
        "agent_id": "agent-director",
        "public_jwk": jwk,
        "requested_scopes": {"director:read"},
        "possession_proof": proof,
    }
    issuer.issue(**args)
    with pytest.raises(WorkloadIdentityError, match="nonce_invalid_or_proof_replayed"):
        issuer.issue(**args)


def test_issuance_and_resource_dpop_nonces_are_domain_separated(
    issuer, verifier, dpop_key, clock
):
    private, jwk = dpop_key
    token = issue_token(issuer, private, jwk)
    principal = verifier.verify(token)
    store = MemoryReplayStore()
    nonce = issue_dpop_nonce(
        store,
        key_thumbprint=principal.confirmation_thumbprint,
        session_id=principal.session_id,
        purpose="issuance",
    )
    proof = make_dpop_proof(
        private, jwk, token=token, nonce=nonce, iat=clock[0]
    )
    with pytest.raises(WorkloadIdentityError, match="nonce_invalid_or_proof_replayed"):
        DPoPVerifier(
            store, token_verifier=verifier, clock=lambda: clock[0]
        ).verify(
            access_token=token,
            principal=principal,
            proof=proof,
            method="GET",
            target_uri="https://api.kdo.internal/director/state",
        )


def test_redis_replay_adapter_uses_atomic_nonce_and_proof_claims():
    class FakeRedis:
        def __init__(self):
            self.values = {}
            self.eval_calls = 0

        def set(self, key, value, ex, nx):
            if nx and key in self.values:
                return None
            self.values[key] = value
            return True

        def eval(self, script, numkeys, nonce_key, proof_key, binding, ttl):
            self.eval_calls += 1
            assert numkeys == 2
            assert "redis.call('DEL', KEYS[1])" in script
            assert "redis.call('SET', KEYS[2]" in script
            if proof_key in self.values or self.values.get(nonce_key) != binding:
                return 0
            del self.values[nonce_key]
            self.values[proof_key] = binding
            return 1

    redis = FakeRedis()
    store = RedisDPoPReplayStore(redis)
    kwargs = {
        "key_thumbprint": "thumbprint-1",
        "session_id": "session-1",
        "nonce": "one-time-nonce",
        "ttl_seconds": 60,
    }
    assert store.issue_nonce(**kwargs, purpose="issuance")
    assert not store.consume_nonce_and_claim_proof(
        **kwargs, purpose="resource", proof_jti="proof-1"
    )
    assert store.consume_nonce_and_claim_proof(
        **kwargs, purpose="issuance", proof_jti="proof-1"
    )
    assert not store.consume_nonce_and_claim_proof(
        **kwargs, purpose="issuance", proof_jti="proof-1"
    )
    assert redis.eval_calls == 3


def test_redis_replay_adapter_fails_closed_on_store_errors():
    class BrokenRedis:
        def set(self, *args, **kwargs):
            raise OSError("redis unavailable")

    store = RedisDPoPReplayStore(BrokenRedis())
    with pytest.raises(WorkloadReplayStoreUnavailable):
        store.issue_nonce(
            key_thumbprint="thumbprint-1",
            session_id="session-1",
            purpose="resource",
            nonce="nonce",
            ttl_seconds=60,
        )



def test_issuer_can_mint_only_the_separately_granted_advisory_swarm_scope(
    issuer, verifier, dpop_key, grant
):
    private, jwk = dpop_key
    from dataclasses import replace

    issuer.grant_resolver.grant = replace(
        grant,
        granted_scopes=frozenset({"director:read", "director:swarm"}),
    )
    token = issue_token(
        issuer, private, jwk, scopes={"director:read", "director:swarm"}
    )
    principal = verifier.verify(token)
    assert principal.scopes == frozenset({"director:read", "director:swarm"})
    assert "director:dispatch" not in principal.scopes


def test_issuer_can_mint_only_the_separately_granted_publish_handoff_scope(
    issuer, verifier, dpop_key, grant
):
    private, jwk = dpop_key
    from dataclasses import replace

    issuer.grant_resolver.grant = replace(
        grant,
        granted_scopes=frozenset({"director:read", "director:dispatch", "director:swarm", "director:publish_handoff"}),
    )
    token = issue_token(
        issuer, private, jwk, scopes={"director:read", "director:dispatch", "director:swarm", "director:publish_handoff"}
    )
    principal = verifier.verify(token)
    assert principal.scopes == frozenset({"director:read", "director:dispatch", "director:swarm", "director:publish_handoff"})


def test_engineering_session_renewal_nonce_is_key_bound_and_one_time(dpop_key, clock):
    private, jwk = dpop_key
    thumbprint = public_jwk_thumbprint(jwk)
    session_binding = "engineering-renewal:agent-engineering"
    replay = MemoryReplayStore()
    nonce = issue_dpop_nonce(
        replay, key_thumbprint=thumbprint, session_id=session_binding,
        purpose="session_renewal",
    )
    header = {"typ": "dpop+jwt", "alg": "EdDSA", "jwk": jwk}
    claims = {
        "htm": "POST",
        "htu": "https://api.kdo.internal/director/workload/engineering/session-renewal",
        "iat": clock[0], "jti": "engineering-renewal-proof-1", "nonce": nonce,
    }
    signing_input = _jws_signing_input(header, claims)
    proof = signing_input.decode() + "." + _b64u_encode(private.sign(signing_input))
    verifier = WorkloadKeyPossessionVerifier(replay, clock=lambda: clock[0])
    kwargs = {
        "proof": proof, "expected_thumbprint": thumbprint,
        "session_id": session_binding, "method": "POST",
        "target_uri": "https://api.kdo.internal/director/workload/engineering/session-renewal",
        "purpose": "session_renewal",
    }
    verifier.verify(**kwargs)
    with pytest.raises(WorkloadIdentityError, match="nonce_invalid_or_proof_replayed"):
        verifier.verify(**kwargs)

