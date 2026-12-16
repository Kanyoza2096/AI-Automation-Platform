"""Isolated Director workload-token and DPoP security primitives.

This module deliberately has no application routes and no default key source.
A production caller must inject:
  * a dedicated workload Ed25519 key provider (never event-provenance keys),
  * a server-side grant resolver backed by the Agent Registry and key/session
    binding records, and
  * an atomic replay store (Redis adapter included below).

The resolver is the trust boundary: it must derive active status, workspace,
agent, session, registered public-key thumbprint and current grants from
trusted server-side records. Request-supplied scopes are only a narrowing
request; they cannot create grants.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from dataclasses import dataclass
from typing import Any, Mapping, Protocol
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)


ALLOWED_DIRECTOR_SCOPES = frozenset({
    "director:read", "director:dispatch", "director:swarm", "director:publish_handoff",
    # These are separate, explicitly granted capabilities for the verifier API;
    # they do not imply Director execution or publishing authority.
    "verification:request", "verification:read",
})
# Workload capabilities are globally allowlisted, then narrowed by the
# registered agent class and its live Agent Registry grants.
ALLOWED_ENGINEERING_WORKER_SCOPES = frozenset({"engineering:execute_build"})
ALLOWED_WORKLOAD_SCOPES = ALLOWED_DIRECTOR_SCOPES | ALLOWED_ENGINEERING_WORKER_SCOPES
MAX_WORKLOAD_TOKEN_LIFETIME_SECONDS = 300
DPOP_CLOCK_SKEW_SECONDS = 60
DPOP_REPLAY_TTL_SECONDS = 120
DPOP_NONCE_TTL_SECONDS = 60


class WorkloadIdentityError(ValueError):
    """Base class for rejected workload credentials or proofs."""


class WorkloadKeyUnavailable(RuntimeError):
    """A dedicated workload signing/verification key is unavailable."""


class WorkloadReplayStoreUnavailable(RuntimeError):
    """The atomic DPoP replay/nonce store is unavailable."""


class WorkloadGrantResolver(Protocol):
    def resolve_active_grant(
        self, *, workspace_id: str, agent_id: str, key_thumbprint: str
    ) -> "WorkloadGrant | None": ...


class WorkloadKeyProvider(Protocol):
    def signing_key(self, kid: str) -> Ed25519PrivateKey: ...

    def verification_key(self, kid: str) -> Ed25519PublicKey: ...


class DPoPReplayStore(Protocol):
    def issue_nonce(
        self, *, key_thumbprint: str, session_id: str, purpose: str,
        nonce: str, ttl_seconds: int
    ) -> bool: ...

    def consume_nonce_and_claim_proof(
        self,
        *,
        key_thumbprint: str,
        session_id: str,
        purpose: str,
        nonce: str,
        proof_jti: str,
        ttl_seconds: int,
    ) -> bool: ...


@dataclass(frozen=True)
class WorkloadGrant:
    """Server-resolved active grant; never construct from an HTTP request."""

    workspace_id: str
    agent_id: str
    session_id: str
    environment: str
    key_thumbprint: str
    agent_status: str
    session_status: str
    granted_scopes: frozenset[str]
    # Registry session expiry used only for client-side proactive renewal
    # scheduling. It never affects token scope or authority.
    session_expires_at: Any = None


@dataclass(frozen=True)
class VerifiedWorkloadPrincipal:
    issuer: str
    audience: str
    subject: str
    agent_id: str
    workspace_id: str
    environment: str
    session_id: str
    scopes: frozenset[str]
    token_id: str
    confirmation_thumbprint: str
    issued_at: int
    expires_at: int
    actor_type: str = "agent"


def _b64u_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _b64u_decode(value: str) -> bytes:
    if not isinstance(value, str) or not value or any(ch.isspace() for ch in value):
        raise WorkloadIdentityError("invalid_base64url")
    try:
        raw = value.encode("ascii")
        return base64.b64decode(
            raw + b"=" * ((4 - len(raw) % 4) % 4),
            altchars=b"-_",
            validate=True,
        )
    except (UnicodeEncodeError, ValueError) as exc:
        raise WorkloadIdentityError("invalid_base64url") from exc


def _json_object(raw: bytes) -> dict[str, Any]:
    def reject_duplicates(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise WorkloadIdentityError("duplicate_json_member")
            result[key] = value
        return result

    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=reject_duplicates)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkloadIdentityError("invalid_json") from exc
    if not isinstance(value, dict):
        raise WorkloadIdentityError("json_object_required")
    return value


def _jws_signing_input(header: Mapping[str, Any], claims: Mapping[str, Any]) -> bytes:
    left = _b64u_encode(
        json.dumps(dict(header), sort_keys=True, separators=(",", ":")).encode()
    )
    right = _b64u_encode(
        json.dumps(dict(claims), sort_keys=True, separators=(",", ":")).encode()
    )
    return f"{left}.{right}".encode("ascii")


def _decode_compact_jws(token: str) -> tuple[dict[str, Any], dict[str, Any], bytes]:
    if not isinstance(token, str) or len(token) > 16384:
        raise WorkloadIdentityError("invalid_compact_jws")
    parts = token.split(".")
    if len(parts) != 3:
        raise WorkloadIdentityError("invalid_compact_jws")
    header = _json_object(_b64u_decode(parts[0]))
    claims = _json_object(_b64u_decode(parts[1]))
    signature = _b64u_decode(parts[2])
    return header, claims, signature


def public_jwk_thumbprint(jwk: Mapping[str, Any]) -> str:
    """RFC 7638 thumbprint for an Ed25519 public OKP JWK."""
    if not isinstance(jwk, Mapping) or set(jwk) != {"kty", "crv", "x"}:
        raise WorkloadIdentityError("invalid_dpop_jwk")
    if jwk.get("kty") != "OKP" or jwk.get("crv") != "Ed25519":
        raise WorkloadIdentityError("unsupported_dpop_key")
    public_bytes = _b64u_decode(jwk.get("x", ""))
    if len(public_bytes) != 32:
        raise WorkloadIdentityError("invalid_dpop_public_key")
    canonical = json.dumps(
        {"crv": "Ed25519", "kty": "OKP", "x": _b64u_encode(public_bytes)},
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return _b64u_encode(hashlib.sha256(canonical).digest())


def _public_key_from_jwk(jwk: Mapping[str, Any]) -> Ed25519PublicKey:
    public_jwk_thumbprint(jwk)
    return Ed25519PublicKey.from_public_bytes(_b64u_decode(jwk["x"]))


def canonicalize_htu(uri: str) -> str:
    """Normalize the DPoP target URI; query and fragment are excluded by spec."""
    try:
        parts = urlsplit(str(uri))
        if parts.scheme.lower() != "https" or not parts.hostname:
            raise WorkloadIdentityError("https_target_uri_required")
        if parts.username is not None or parts.password is not None:
            raise WorkloadIdentityError("invalid_target_uri")
        host = parts.hostname.lower()
        port = parts.port
        authority = host if port in (None, 443) else f"{host}:{port}"
        path = parts.path or "/"
        return f"https://{authority}{path}"
    except ValueError as exc:
        raise WorkloadIdentityError("invalid_target_uri") from exc


class WorkloadKeyPossessionVerifier:
    """Require a nonce-bound signature from the registered key before issuance."""

    def __init__(
        self,
        replay_store: DPoPReplayStore,
        *,
        clock=time.time,
        clock_skew_seconds: int = DPOP_CLOCK_SKEW_SECONDS,
    ):
        self.replay_store = replay_store
        self.clock = clock
        self.clock_skew_seconds = int(clock_skew_seconds)

    def verify(
        self,
        *,
        proof: str,
        expected_thumbprint: str,
        session_id: str,
        method: str,
        target_uri: str,
        purpose: str = "issuance",
    ) -> None:
        if purpose not in {"issuance", "session_renewal"}:
            raise WorkloadIdentityError("invalid_workload_possession_purpose")
        header, claims, signature = _decode_compact_jws(proof)
        if set(header) != {"typ", "alg", "jwk"}:
            raise WorkloadIdentityError("invalid_workload_possession_header")
        if header.get("typ") != "dpop+jwt" or header.get("alg") != "EdDSA":
            raise WorkloadIdentityError("invalid_workload_possession_type_or_algorithm")
        jwk = header.get("jwk")
        if not isinstance(jwk, dict):
            raise WorkloadIdentityError("workload_possession_public_jwk_required")
        thumbprint = public_jwk_thumbprint(jwk)
        if thumbprint != expected_thumbprint:
            raise WorkloadIdentityError("workload_possession_key_binding_mismatch")
        try:
            _public_key_from_jwk(jwk).verify(
                signature, ".".join(proof.split(".")[:2]).encode("ascii")
            )
        except InvalidSignature as exc:
            raise WorkloadIdentityError("invalid_workload_possession_signature") from exc

        required = {"htm", "htu", "iat", "jti", "nonce"}
        if not required.issubset(claims):
            raise WorkloadIdentityError("missing_workload_possession_claim")
        if claims["htm"] != str(method).upper():
            raise WorkloadIdentityError("workload_possession_method_mismatch")
        if canonicalize_htu(claims["htu"]) != canonicalize_htu(target_uri):
            raise WorkloadIdentityError("workload_possession_target_uri_mismatch")
        issued_at = claims["iat"]
        if isinstance(issued_at, bool) or not isinstance(issued_at, int):
            raise WorkloadIdentityError("invalid_workload_possession_issued_at")
        if abs(int(self.clock()) - issued_at) > self.clock_skew_seconds:
            raise WorkloadIdentityError("workload_possession_proof_expired")
        proof_jti = claims["jti"]
        nonce = claims["nonce"]
        if not isinstance(proof_jti, str) or not proof_jti or len(proof_jti) > 128:
            raise WorkloadIdentityError("invalid_workload_possession_jti")
        if not isinstance(nonce, str) or not nonce:
            raise WorkloadIdentityError("invalid_workload_possession_nonce")
        try:
            consumed = self.replay_store.consume_nonce_and_claim_proof(
                key_thumbprint=thumbprint,
                session_id=session_id,
                purpose=purpose,
                nonce=nonce,
                proof_jti=proof_jti,
                ttl_seconds=DPOP_REPLAY_TTL_SECONDS,
            )
        except Exception as exc:
            raise WorkloadReplayStoreUnavailable(
                "workload key-possession replay check unavailable"
            ) from exc
        if not consumed:
            raise WorkloadIdentityError(
                "workload_possession_nonce_invalid_or_proof_replayed"
            )


class WorkloadTokenIssuer:
    """Issue short-lived EdDSA tokens from server-resolved Agent Registry grants."""

    def __init__(
        self,
        *,
        issuer: str,
        audience: str,
        key_id: str,
        key_provider: WorkloadKeyProvider,
        grant_resolver: WorkloadGrantResolver,
        possession_verifier: WorkloadKeyPossessionVerifier,
        token_endpoint_uri: str,
        token_lifetime_seconds: int = MAX_WORKLOAD_TOKEN_LIFETIME_SECONDS,
        clock=time.time,
    ):
        if not issuer or not audience or not key_id:
            raise ValueError("issuer, audience and key_id are required")
        if not 1 <= int(token_lifetime_seconds) <= MAX_WORKLOAD_TOKEN_LIFETIME_SECONDS:
            raise ValueError("workload token lifetime must be between 1 and 300 seconds")
        self.issuer = issuer
        self.audience = audience
        self.key_id = key_id
        self.key_provider = key_provider
        self.grant_resolver = grant_resolver
        self.possession_verifier = possession_verifier
        self.token_endpoint_uri = canonicalize_htu(token_endpoint_uri)
        self.token_lifetime_seconds = int(token_lifetime_seconds)
        self.clock = clock

    def issue(
        self,
        *,
        workspace_id: str,
        agent_id: str,
        public_jwk: Mapping[str, Any],
        requested_scopes: set[str] | frozenset[str] | tuple[str, ...] | list[str],
        possession_proof: str,
    ) -> str:
        workspace = str(workspace_id or "").strip()
        agent = str(agent_id or "").strip()
        if not workspace or not agent:
            raise WorkloadIdentityError("workspace_and_agent_required")
        thumbprint = public_jwk_thumbprint(public_jwk)
        if isinstance(requested_scopes, str):
            raise WorkloadIdentityError("requested_scope_collection_required")
        try:
            requested = frozenset(str(scope).strip() for scope in requested_scopes)
        except TypeError as exc:
            raise WorkloadIdentityError("requested_scope_collection_required") from exc
        if not requested or not requested.issubset(ALLOWED_WORKLOAD_SCOPES):
            raise WorkloadIdentityError("requested_scope_not_allowed")

        # Only this server-side resolver can establish current identity, key
        # binding, active status, session and registry grants.
        grant = self.grant_resolver.resolve_active_grant(
            workspace_id=workspace,
            agent_id=agent,
            key_thumbprint=thumbprint,
        )
        if not isinstance(grant, WorkloadGrant):
            raise WorkloadIdentityError("active_workload_grant_not_found")
        if (
            grant.workspace_id != workspace
            or grant.agent_id != agent
            or grant.key_thumbprint != thumbprint
            or not grant.environment
            or grant.agent_status != "active"
            or grant.session_status != "active"
            or not grant.session_id
        ):
            raise WorkloadIdentityError("workload_binding_inactive_or_mismatched")
        if not grant.granted_scopes.issubset(ALLOWED_WORKLOAD_SCOPES):
            raise WorkloadIdentityError("registry_contains_unapproved_workload_scope")
        scopes = requested.intersection(grant.granted_scopes)
        if not scopes:
            raise WorkloadIdentityError("no_requested_scope_is_granted")
        if not isinstance(possession_proof, str) or not possession_proof:
            raise WorkloadIdentityError("workload_key_possession_proof_required")
        self.possession_verifier.verify(
            proof=possession_proof,
            expected_thumbprint=thumbprint,
            session_id=grant.session_id,
            method="POST",
            target_uri=self.token_endpoint_uri,
        )

        now = int(self.clock())
        claims = {
            "iss": self.issuer,
            "aud": self.audience,
            "sub": f"agent:{agent}",
            "actor_type": "agent",
            "agent_id": agent,
            "workspace_id": workspace,
            "environment": grant.environment,
            "sid": grant.session_id,
            "scope": sorted(scopes),
            "iat": now,
            "nbf": now,
            "exp": now + self.token_lifetime_seconds,
            "jti": secrets.token_urlsafe(24),
            "cnf": {"jkt": thumbprint},
        }
        header = {"alg": "EdDSA", "kid": self.key_id, "typ": "JWT"}
        signing_input = _jws_signing_input(header, claims)
        try:
            private_key = self.key_provider.signing_key(self.key_id)
            if not isinstance(private_key, Ed25519PrivateKey):
                raise WorkloadKeyUnavailable("workload signing key is not Ed25519")
            signature = private_key.sign(signing_input)
        except WorkloadKeyUnavailable:
            raise
        except Exception as exc:
            raise WorkloadKeyUnavailable("dedicated workload signing key unavailable") from exc
        return signing_input.decode("ascii") + "." + _b64u_encode(signature)


class WorkloadTokenVerifier:
    """Verify workload JWTs against a dedicated public-key provider."""

    def __init__(
        self,
        *,
        issuer: str,
        audience: str,
        key_provider: WorkloadKeyProvider,
        clock=time.time,
    ):
        self.issuer = issuer
        self.audience = audience
        self.key_provider = key_provider
        self.clock = clock

    def verify(self, token: str) -> VerifiedWorkloadPrincipal:
        header, claims, signature = _decode_compact_jws(token)
        if set(header) != {"alg", "kid", "typ"}:
            raise WorkloadIdentityError("invalid_workload_jwt_header")
        if header.get("alg") != "EdDSA" or header.get("typ") != "JWT":
            raise WorkloadIdentityError("unsupported_workload_jwt_algorithm_or_type")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise WorkloadIdentityError("workload_key_id_required")
        signing_input = ".".join(token.split(".")[:2]).encode("ascii")
        try:
            public_key = self.key_provider.verification_key(kid)
            if not isinstance(public_key, Ed25519PublicKey):
                raise WorkloadKeyUnavailable("workload verification key is not Ed25519")
            public_key.verify(signature, signing_input)
        except InvalidSignature as exc:
            raise WorkloadIdentityError("invalid_workload_token_signature") from exc
        except WorkloadKeyUnavailable:
            raise
        except Exception as exc:
            raise WorkloadKeyUnavailable("workload verification key unavailable") from exc

        required = {
            "iss", "aud", "sub", "actor_type", "agent_id", "workspace_id",
            "environment", "sid", "scope", "iat", "nbf", "exp", "jti", "cnf",
        }
        if not required.issubset(claims):
            raise WorkloadIdentityError("missing_workload_token_claim")
        if claims["iss"] != self.issuer or claims["aud"] != self.audience:
            raise WorkloadIdentityError("workload_issuer_or_audience_mismatch")
        if claims["actor_type"] != "agent":
            raise WorkloadIdentityError("invalid_workload_actor_type")
        agent = claims["agent_id"]
        workspace = claims["workspace_id"]
        environment = claims["environment"]
        session = claims["sid"]
        if not all(isinstance(v, str) and v for v in (agent, workspace, environment, session)):
            raise WorkloadIdentityError("invalid_workload_identity_claim")
        if claims["sub"] != f"agent:{agent}":
            raise WorkloadIdentityError("workload_subject_mismatch")
        if (
            isinstance(claims["iat"], bool)
            or isinstance(claims["nbf"], bool)
            or isinstance(claims["exp"], bool)
            or not all(isinstance(claims[k], int) for k in ("iat", "nbf", "exp"))
        ):
            raise WorkloadIdentityError("invalid_workload_time_claim")
        now = int(self.clock())
        issued, not_before, expires = claims["iat"], claims["nbf"], claims["exp"]
        if issued > now or not_before > now or expires <= now:
            raise WorkloadIdentityError("workload_token_not_current")
        if expires <= issued or expires - issued > MAX_WORKLOAD_TOKEN_LIFETIME_SECONDS:
            raise WorkloadIdentityError("workload_token_lifetime_exceeded")
        scopes = claims["scope"]
        if (
            not isinstance(scopes, list)
            or not scopes
            or any(not isinstance(x, str) for x in scopes)
            or len(scopes) != len(set(scopes))
            or not set(scopes).issubset(ALLOWED_WORKLOAD_SCOPES)
        ):
            raise WorkloadIdentityError("invalid_workload_scope_claim")
        token_id = claims["jti"]
        if not isinstance(token_id, str) or not token_id or len(token_id) > 128:
            raise WorkloadIdentityError("invalid_workload_token_id")
        confirmation = claims["cnf"]
        if not isinstance(confirmation, dict) or set(confirmation) != {"jkt"}:
            raise WorkloadIdentityError("invalid_workload_confirmation")
        thumbprint = confirmation["jkt"]
        if not isinstance(thumbprint, str) or len(_b64u_decode(thumbprint)) != 32:
            raise WorkloadIdentityError("invalid_workload_confirmation_thumbprint")

        return VerifiedWorkloadPrincipal(
            issuer=self.issuer,
            audience=self.audience,
            subject=claims["sub"],
            agent_id=agent,
            workspace_id=workspace,
            environment=environment,
            session_id=session,
            scopes=frozenset(scopes),
            token_id=token_id,
            confirmation_thumbprint=thumbprint,
            issued_at=issued,
            expires_at=expires,
        )


class RedisDPoPReplayStore:
    """Atomic Redis nonce/replay store. Redis client is injected by the host app."""

    _CONSUME_SCRIPT = """
    if redis.call('GET', KEYS[2]) then return 0 end
    if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
    redis.call('DEL', KEYS[1])
    redis.call('SET', KEYS[2], ARGV[1], 'EX', ARGV[2], 'NX')
    return 1
    """

    def __init__(self, redis_client: Any, *, prefix: str = "kdo:dpop:v1"):
        if redis_client is None:
            raise ValueError("Redis client is required")
        self.redis = redis_client
        self.prefix = prefix.rstrip(":")

    @staticmethod
    def _binding(key_thumbprint: str, session_id: str, purpose: str) -> str:
        return hashlib.sha256(
            f"{key_thumbprint}|{session_id}|{purpose}".encode()
        ).hexdigest()

    def _keys(
        self, key_thumbprint: str, session_id: str, purpose: str,
        nonce: str, proof_jti: str = ""
    ):
        binding = self._binding(key_thumbprint, session_id, purpose)
        tag = "{" + binding + "}"
        nonce_digest = hashlib.sha256(nonce.encode()).hexdigest()
        nonce_key = f"{self.prefix}:{tag}:nonce:{nonce_digest}"
        proof_key = f"{self.prefix}:{tag}:proof:{hashlib.sha256(proof_jti.encode()).hexdigest()}" if proof_jti else ""
        return binding, nonce_key, proof_key

    def issue_nonce(
        self, *, key_thumbprint: str, session_id: str, purpose: str,
        nonce: str, ttl_seconds: int
    ) -> bool:
        try:
            binding, nonce_key, _ = self._keys(
                key_thumbprint, session_id, purpose, nonce
            )
            setter = getattr(self.redis, "set_distributed", None)
            if callable(setter):
                return bool(setter(nonce_key, binding, ex=int(ttl_seconds), nx=True))
            if getattr(self.redis, "mode", "") == "upstash":
                raise WorkloadReplayStoreUnavailable("Upstash client lacks strict distributed nonce storage")
            return bool(self.redis.set(nonce_key, binding, ex=int(ttl_seconds), nx=True))
        except Exception as exc:
            raise WorkloadReplayStoreUnavailable("could not persist DPoP nonce") from exc

    def consume_nonce_and_claim_proof(
        self,
        *,
        key_thumbprint: str,
        session_id: str,
        purpose: str,
        nonce: str,
        proof_jti: str,
        ttl_seconds: int,
    ) -> bool:
        try:
            binding, nonce_key, proof_key = self._keys(
                key_thumbprint, session_id, purpose, nonce, proof_jti
            )
            traditional = getattr(self.redis, "_redis_client", None)
            if traditional is not None and getattr(self.redis, "mode", "") == "traditional":
                result = traditional.eval(
                    self._CONSUME_SCRIPT, 2, nonce_key, proof_key, binding, int(ttl_seconds)
                )
            elif hasattr(self.redis, "eval"):
                result = self.redis.eval(
                    self._CONSUME_SCRIPT, 2, nonce_key, proof_key, binding, int(ttl_seconds)
                )
            elif getattr(self.redis, "mode", "") == "upstash" and hasattr(self.redis, "_cmd"):
                response = self.redis._cmd(
                    "EVAL", self._CONSUME_SCRIPT, "2", nonce_key, proof_key,
                    binding, str(int(ttl_seconds))
                )
                result = response.get("result") if isinstance(response, dict) else None
            else:
                raise WorkloadReplayStoreUnavailable("Redis client has no atomic EVAL capability")
            return int(result or 0) == 1
        except Exception as exc:
            raise WorkloadReplayStoreUnavailable(
                "atomic DPoP replay check unavailable"
            ) from exc


def issue_dpop_nonce(
    replay_store: DPoPReplayStore,
    *,
    key_thumbprint: str,
    session_id: str,
    purpose: str = "resource",
    ttl_seconds: int = DPOP_NONCE_TTL_SECONDS,
) -> str:
    if (
        not key_thumbprint or not session_id
        or purpose not in {"issuance", "resource", "session_renewal"}
        or not 1 <= ttl_seconds <= DPOP_NONCE_TTL_SECONDS
    ):
        raise WorkloadIdentityError("invalid_dpop_nonce_binding")
    for _ in range(3):
        nonce = secrets.token_urlsafe(32)
        if replay_store.issue_nonce(
            key_thumbprint=key_thumbprint,
            session_id=session_id,
            purpose=purpose,
            nonce=nonce,
            ttl_seconds=ttl_seconds,
        ):
            return nonce
    raise WorkloadReplayStoreUnavailable("could not allocate unique DPoP nonce")


class DPoPVerifier:
    """Validate a per-request Ed25519 proof and atomically consume its nonce/JTI."""

    def __init__(
        self,
        replay_store: DPoPReplayStore,
        *,
        token_verifier: WorkloadTokenVerifier,
        clock=time.time,
        clock_skew_seconds: int = DPOP_CLOCK_SKEW_SECONDS,
    ):
        self.replay_store = replay_store
        self.token_verifier = token_verifier
        self.clock = clock
        self.clock_skew_seconds = int(clock_skew_seconds)

    def verify(
        self,
        *,
        access_token: str,
        principal: VerifiedWorkloadPrincipal,
        proof: str,
        method: str,
        target_uri: str,
    ) -> None:
        # Bind the DPoP check to the exact signed access token. A caller must
        # not be able to pair token A with a separately verified principal B.
        token_principal = self.token_verifier.verify(access_token)
        if token_principal != principal:
            raise WorkloadIdentityError("dpop_principal_token_mismatch")
        header, claims, signature = _decode_compact_jws(proof)
        if set(header) != {"typ", "alg", "jwk"}:
            raise WorkloadIdentityError("invalid_dpop_header")
        if header.get("typ") != "dpop+jwt" or header.get("alg") != "EdDSA":
            raise WorkloadIdentityError("invalid_dpop_type_or_algorithm")
        jwk = header.get("jwk")
        if not isinstance(jwk, dict):
            raise WorkloadIdentityError("dpop_public_jwk_required")
        thumbprint = public_jwk_thumbprint(jwk)
        if thumbprint != principal.confirmation_thumbprint:
            raise WorkloadIdentityError("dpop_key_binding_mismatch")
        try:
            _public_key_from_jwk(jwk).verify(
                signature, ".".join(proof.split(".")[:2]).encode("ascii")
            )
        except InvalidSignature as exc:
            raise WorkloadIdentityError("invalid_dpop_signature") from exc

        required = {"htm", "htu", "iat", "jti", "ath", "nonce"}
        if not required.issubset(claims):
            raise WorkloadIdentityError("missing_dpop_claim")
        if claims["htm"] != str(method).upper():
            raise WorkloadIdentityError("dpop_method_mismatch")
        if canonicalize_htu(claims["htu"]) != canonicalize_htu(target_uri):
            raise WorkloadIdentityError("dpop_target_uri_mismatch")
        if isinstance(claims["iat"], bool) or not isinstance(claims["iat"], int):
            raise WorkloadIdentityError("invalid_dpop_issued_at")
        now = int(self.clock())
        if abs(now - claims["iat"]) > self.clock_skew_seconds:
            raise WorkloadIdentityError("dpop_proof_expired")
        proof_jti = claims["jti"]
        nonce = claims["nonce"]
        if not isinstance(proof_jti, str) or not proof_jti or len(proof_jti) > 128:
            raise WorkloadIdentityError("invalid_dpop_jti")
        if not isinstance(nonce, str) or not nonce:
            raise WorkloadIdentityError("invalid_dpop_nonce")
        expected_ath = _b64u_encode(hashlib.sha256(access_token.encode()).digest())
        if claims["ath"] != expected_ath:
            raise WorkloadIdentityError("dpop_access_token_hash_mismatch")

        try:
            consumed = self.replay_store.consume_nonce_and_claim_proof(
                key_thumbprint=thumbprint,
                session_id=principal.session_id,
                purpose="resource",
                nonce=nonce,
                proof_jti=proof_jti,
                ttl_seconds=DPOP_REPLAY_TTL_SECONDS,
            )
        except WorkloadReplayStoreUnavailable:
            raise
        except Exception as exc:
            raise WorkloadReplayStoreUnavailable(
                "atomic DPoP replay check unavailable"
            ) from exc
        if not consumed:
            raise WorkloadIdentityError("dpop_nonce_invalid_or_proof_replayed")


__all__ = [
    "ALLOWED_DIRECTOR_SCOPES",
    "DPoPVerifier",
    "RedisDPoPReplayStore",
    "WorkloadKeyPossessionVerifier",
    "VerifiedWorkloadPrincipal",
    "WorkloadGrant",
    "WorkloadIdentityError",
    "WorkloadKeyUnavailable",
    "WorkloadTokenIssuer",
    "WorkloadTokenVerifier",
    "issue_dpop_nonce",
    "public_jwk_thumbprint",
]
