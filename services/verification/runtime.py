"""Deployable composition for the standalone verifier workload.

This module wires the real adapters together and serves the narrow internal API
in a process that is separate from the Director web service. It is deliberately
*not* imported by the Director application and it adds no deployment manifest.

Composition is fail-closed and side-effect free:

* every dependency is read from an explicit environment variable; there is no
  permissive default, no service-role fallback and no in-memory substitute,
* a missing or malformed value raises
  :class:`VerificationRuntimeConfigurationError` naming only the variable, never
  its value,
* constructing the adapters opens no connection and mutates nothing,
* ``/health/ready`` exists only here, and each probe is a read-only statement.

The operator still owns provisioning the per-workspace database login and its
workspace binding, the read-only registry login, the Redis instance used for
DPoP replay, the verifier signing seed, the Director public verification key and
LLM provider credentials. None of those are created by this code.
"""
from __future__ import annotations

import base64
import binascii
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from core.director_workload_identity import (
    DPoPVerifier,
    RedisDPoPReplayStore,
    WorkloadKeyUnavailable,
    WorkloadTokenVerifier,
)
from core.director_workload_grant_resolver import PostgresDirectorWorkloadGrantResolver
from .canonical_task_source import DirectorCanonicalTaskSource, PostgresMissionTaskReader
from .db_boundary import assert_read_only_transaction, assert_verification_role
from .evidence_source import KdoTestingEvidenceSource, PostgresEvidenceReaders
from .key_provider import VerificationSigningKey
from .postgres_store import PostgresVerificationRecordStore
from .readiness_diagnostics import WorkspaceBindingNotSingle, WorkspaceTableNotFenced
from .reviewer import KdoIndependentReviewer
from .service import create_verification_app
from .workload_auth import DirectorVerificationWorkloadAuthenticator

VERIFIER_ID_ENV = "KDO_VERIFICATION_VERIFIER_ID"
SIGNING_KEY_ID_ENV = "KDO_VERIFICATION_SIGNING_KEY_ID"
SIGNING_PRIVATE_KEY_ENV = "KDO_VERIFICATION_SIGNING_PRIVATE_KEY_B64"
DATABASE_URL_ENV = "KDO_VERIFICATION_DATABASE_URL"
DIRECTOR_SERVICE_ID_ENV = "KDO_VERIFICATION_DIRECTOR_SERVICE_ID"
PUBLIC_ORIGIN_ENV = "KDO_VERIFICATION_PUBLIC_ORIGIN"
DIRECTOR_ISSUER_ENV = "KDO_VERIFICATION_DIRECTOR_WORKLOAD_ISSUER"
DIRECTOR_AUDIENCE_ENV = "KDO_VERIFICATION_DIRECTOR_WORKLOAD_AUDIENCE"
DIRECTOR_PUBLIC_KEY_ENV = "KDO_VERIFICATION_DIRECTOR_WORKLOAD_PUBLIC_KEY_B64URL"
DIRECTOR_PUBLIC_KEY_ID_ENV = "KDO_VERIFICATION_DIRECTOR_WORKLOAD_KEY_ID"
REGISTRY_READ_URL_ENV = "KDO_VERIFICATION_REGISTRY_READ_DATABASE_URL"
DPOP_REDIS_URL_ENV = "KDO_VERIFICATION_DPOP_REDIS_URL"
DPOP_REDIS_TOKEN_ENV = "KDO_VERIFICATION_DPOP_REDIS_TOKEN"
REVIEWER_CALLER_ENV = "KDO_VERIFICATION_REVIEWER_CALLER"
REVIEWER_PROVIDERS_ENV = "KDO_VERIFICATION_REVIEWER_ALLOWED_PROVIDERS"
REVIEWER_MAX_TOKENS_ENV = "KDO_VERIFICATION_REVIEWER_MAX_TOKENS"
MAX_CHAIN_RECORDS_ENV = "KDO_VERIFICATION_MAX_CHAIN_RECORDS"

REQUIRED_ENVIRONMENT = (
    VERIFIER_ID_ENV,
    SIGNING_KEY_ID_ENV,
    SIGNING_PRIVATE_KEY_ENV,
    DATABASE_URL_ENV,
    DIRECTOR_SERVICE_ID_ENV,
    PUBLIC_ORIGIN_ENV,
    DIRECTOR_ISSUER_ENV,
    DIRECTOR_AUDIENCE_ENV,
    DIRECTOR_PUBLIC_KEY_ENV,
    DIRECTOR_PUBLIC_KEY_ID_ENV,
    REGISTRY_READ_URL_ENV,
    DPOP_REDIS_URL_ENV,
)

READABLE_TABLES = (
    "kdo_verification_records",
    "kdo_verification_workspace_bindings",
    "director_tasks",
    "director_missions",
    "director_mission_events",
    "kdo_system_testing_evidence",
)


class VerificationRuntimeConfigurationError(RuntimeError):
    """Required verifier configuration is absent or invalid."""

    def __init__(self, missing: Sequence[str] = (), invalid: Sequence[str] = ()) -> None:
        self.missing = tuple(missing)
        self.invalid = tuple(invalid)
        parts = []
        if self.missing:
            parts.append("missing=" + ",".join(self.missing))
        if self.invalid:
            parts.append("invalid=" + ",".join(self.invalid))
        super().__init__(
            "verification_runtime_configuration_invalid:" + ";".join(parts)
        )


def _text(value: Any) -> str:
    return str(value or "").strip()


def _decode_key(value: str, *, url_safe: bool) -> bytes:
    encoded = _text(value)
    if not encoded:
        raise ValueError("empty")
    try:
        if url_safe:
            raw = encoded.encode("ascii")
            return base64.urlsafe_b64decode(raw + b"=" * ((4 - len(raw) % 4) % 4))
        return base64.b64decode(encoded, validate=True)
    except (UnicodeEncodeError, ValueError, binascii.Error) as exc:
        raise ValueError("encoding") from exc


def _https_origin(value: str) -> str:
    origin = _text(value).rstrip("/")
    parts = urlsplit(origin)
    if (
        parts.scheme != "https"
        or not parts.netloc
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        raise ValueError("origin")
    return origin


@dataclass(frozen=True)
class VerificationRuntimeConfig:
    verifier_id: str
    signing_key_id: str
    signing_private_key_b64: str
    database_url: str
    expected_director_service_id: str
    public_origin: str
    director_token_issuer: str
    director_token_audience: str
    director_public_key_b64url: str
    director_public_key_id: str
    registry_read_database_url: str
    dpop_redis_url: str
    dpop_redis_token: str = field(default="", repr=False)
    reviewer_caller: str = "verification_reviewer"
    reviewer_allowed_providers: tuple[str, ...] = ()
    reviewer_max_tokens: int = 1800
    max_chain_records: int = 5000

    @classmethod
    def from_environment(
        cls, environ: Mapping[str, str] | None = None
    ) -> "VerificationRuntimeConfig":
        source = os.environ if environ is None else environ
        missing = [name for name in REQUIRED_ENVIRONMENT if not _text(source.get(name))]
        if missing:
            raise VerificationRuntimeConfigurationError(missing=missing)

        invalid: list[str] = []
        values = {name: _text(source.get(name)) for name in REQUIRED_ENVIRONMENT}

        try:
            seed = _decode_key(values[SIGNING_PRIVATE_KEY_ENV], url_safe=False)
            if len(seed) != 32:
                raise ValueError("length")
        except ValueError:
            invalid.append(SIGNING_PRIVATE_KEY_ENV)

        try:
            director_key = _decode_key(values[DIRECTOR_PUBLIC_KEY_ENV], url_safe=True)
            if len(director_key) != 32:
                raise ValueError("length")
        except ValueError:
            invalid.append(DIRECTOR_PUBLIC_KEY_ENV)

        try:
            public_origin = _https_origin(values[PUBLIC_ORIGIN_ENV])
        except ValueError:
            invalid.append(PUBLIC_ORIGIN_ENV)
            public_origin = ""

        verifier_id = values[VERIFIER_ID_ENV]
        signing_key_id = values[SIGNING_KEY_ID_ENV]
        if verifier_id != signing_key_id:
            invalid.append(SIGNING_KEY_ID_ENV)
        if len(verifier_id) > 128:
            invalid.append(VERIFIER_ID_ENV)
        if not values[DIRECTOR_SERVICE_ID_ENV] or len(values[DIRECTOR_SERVICE_ID_ENV]) > 128:
            invalid.append(DIRECTOR_SERVICE_ID_ENV)
        if not values[DIRECTOR_ISSUER_ENV] or len(values[DIRECTOR_ISSUER_ENV]) > 256:
            invalid.append(DIRECTOR_ISSUER_ENV)
        if not values[DIRECTOR_AUDIENCE_ENV] or len(values[DIRECTOR_AUDIENCE_ENV]) > 256:
            invalid.append(DIRECTOR_AUDIENCE_ENV)
        if not values[DIRECTOR_PUBLIC_KEY_ID_ENV] or len(values[DIRECTOR_PUBLIC_KEY_ID_ENV]) > 128:
            invalid.append(DIRECTOR_PUBLIC_KEY_ID_ENV)

        database_url = values[DATABASE_URL_ENV]
        if not database_url.startswith(("postgres://", "postgresql://")):
            invalid.append(DATABASE_URL_ENV)
        registry_url = values[REGISTRY_READ_URL_ENV]
        if not registry_url.startswith(("postgres://", "postgresql://")):
            invalid.append(REGISTRY_READ_URL_ENV)
        redis_url = values[DPOP_REDIS_URL_ENV]
        redis_token = _text(source.get(DPOP_REDIS_TOKEN_ENV))
        if redis_url.startswith(("redis://", "rediss://")):
            pass
        elif redis_url.startswith("https://"):
            redis_parts = urlsplit(redis_url)
            if (
                not redis_parts.hostname
                or redis_parts.username is not None
                or redis_parts.password is not None
                or redis_parts.path not in ("", "/")
                or redis_parts.query
                or redis_parts.fragment
            ):
                invalid.append(DPOP_REDIS_URL_ENV)
            if not redis_token:
                invalid.append(DPOP_REDIS_TOKEN_ENV)
        else:
            invalid.append(DPOP_REDIS_URL_ENV)

        reviewer_caller = _text(source.get(REVIEWER_CALLER_ENV)) or "verification_reviewer"
        if len(reviewer_caller) > 64:
            invalid.append(REVIEWER_CALLER_ENV)
        providers = tuple(
            item.strip().lower()
            for item in _text(source.get(REVIEWER_PROVIDERS_ENV)).split(",")
            if item.strip()
        )
        try:
            max_tokens = int(_text(source.get(REVIEWER_MAX_TOKENS_ENV)) or "1800")
            if not 128 <= max_tokens <= 4096:
                raise ValueError("range")
        except ValueError:
            invalid.append(REVIEWER_MAX_TOKENS_ENV)
            max_tokens = 1800
        try:
            max_chain = int(_text(source.get(MAX_CHAIN_RECORDS_ENV)) or "5000")
            if not 1 <= max_chain <= 100_000:
                raise ValueError("range")
        except ValueError:
            invalid.append(MAX_CHAIN_RECORDS_ENV)
            max_chain = 5000

        if invalid:
            raise VerificationRuntimeConfigurationError(invalid=invalid)

        return cls(
            verifier_id=verifier_id,
            signing_key_id=signing_key_id,
            signing_private_key_b64=values[SIGNING_PRIVATE_KEY_ENV],
            database_url=database_url,
            expected_director_service_id=values[DIRECTOR_SERVICE_ID_ENV],
            public_origin=public_origin,
            director_token_issuer=values[DIRECTOR_ISSUER_ENV],
            director_token_audience=values[DIRECTOR_AUDIENCE_ENV],
            director_public_key_b64url=values[DIRECTOR_PUBLIC_KEY_ENV],
            director_public_key_id=values[DIRECTOR_PUBLIC_KEY_ID_ENV],
            registry_read_database_url=registry_url,
            dpop_redis_url=redis_url,
            dpop_redis_token=redis_token,
            reviewer_caller=reviewer_caller,
            reviewer_allowed_providers=providers,
            reviewer_max_tokens=max_tokens,
            max_chain_records=max_chain,
        )

    def signing_key(self) -> VerificationSigningKey:
        seed = _decode_key(self.signing_private_key_b64, url_safe=False)
        return VerificationSigningKey(
            verifier_id=self.verifier_id,
            key_id=self.signing_key_id,
            private_key=Ed25519PrivateKey.from_private_bytes(seed),
        )


class StaticEd25519PublicKeyProvider:
    """Trust one Director workload verification key; never holds a private key."""

    def __init__(self, *, key_id: str, public_key_b64url: str) -> None:
        self.key_id = _text(key_id)
        if not self.key_id:
            raise ValueError("director_workload_key_id_required")
        raw = _decode_key(public_key_b64url, url_safe=True)
        if len(raw) != 32:
            raise ValueError("director_workload_public_key_must_be_32_bytes")
        self._public_key = Ed25519PublicKey.from_public_bytes(raw)

    def verification_key(self, kid: str) -> Ed25519PublicKey:
        if _text(kid) != self.key_id:
            raise WorkloadKeyUnavailable("unknown Director workload verification key")
        return self._public_key

    def signing_key(self, kid: str) -> Ed25519PrivateKey:
        raise WorkloadKeyUnavailable(
            "the verifier does not hold Director workload signing keys"
        )


def _psycopg_factory(database_url: str, *, application_name: str):
    def connect():
        import psycopg
        return psycopg.connect(
            database_url,
            connect_timeout=5,
            application_name=application_name,
        )

    return connect


class DPoPRedisHTTPError(RuntimeError):
    """HTTP failure with a safe, machine-readable status code."""

    def __init__(self, status_code: int):
        self.status_code = int(status_code)
        super().__init__("Upstash REST HTTP request failed")


class UpstashRESTDPoPClient:
    """Strict Upstash REST transport for the shared atomic DPoP replay store.

    This adapter intentionally exposes only PING, SET NX EX, and command
    execution. It has no process-local fallback and never logs credentials.
    """

    mode = "upstash"

    def __init__(self, url: str, token: str, *, timeout: float = 5.0):
        if not url.startswith("https://") or not token:
            raise ValueError("Upstash REST URL and token are required")
        parts = urlsplit(url)
        if (
            not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.path not in ("", "/")
            or parts.query
            or parts.fragment
        ):
            raise ValueError("invalid Upstash REST endpoint")
        import requests

        self.url = url.rstrip("/")
        self.timeout = float(timeout)
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        })

    def _response_json(self, response: Any) -> dict[str, Any]:
        if response.status_code != 200:
            raise DPoPRedisHTTPError(response.status_code)
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("error"):
            raise RuntimeError("Upstash REST command failed")
        return payload

    def ping(self) -> bool:
        response = self.session.get(f"{self.url}/ping", timeout=self.timeout)
        return self._response_json(response).get("result") == "PONG"

    def set_distributed(
        self, key: str, value: str, ex: int | None = None, *, nx: bool = False
    ) -> bool:
        command: list[Any] = ["SET", key, str(value)]
        if nx:
            command.append("NX")
        if ex is not None:
            command.extend(("EX", int(ex)))
        result = self._cmd(*command).get("result")
        return result == "OK"

    def _cmd(self, *args: Any) -> dict[str, Any]:
        response = self.session.post(
            self.url, json=list(args), timeout=self.timeout
        )
        return self._response_json(response)

    def close(self) -> None:
        self.session.close()


def _redis_client(url: str, token: str = ""):
    if url.startswith("https://"):
        return UpstashRESTDPoPClient(url, token)
    import redis
    return redis.from_url(url, decode_responses=True)


def _database_probes(database_url: str) -> dict[str, Any]:
    def probe() -> None:
        import psycopg
        connection = psycopg.connect(
            database_url,
            connect_timeout=5,
            application_name="kdo-verification-readiness",
        )
        try:
            with connection:
                with connection.cursor() as cursor:
                    assert_read_only_transaction(cursor)
                    assert_verification_role(cursor)
                    cursor.execute(
                        """SELECT workspace_id
                             FROM public.kdo_verification_workspace_bindings
                            WHERE database_role_name = session_user::text
                              AND enabled"""
                    )
                    bindings = cursor.fetchall() or []
                    if len(bindings) != 1 or not _text(bindings[0][0]):
                        raise WorkspaceBindingNotSingle(
                            "verification_login_not_bound_to_exactly_one_workspace"
                        )
                    cursor.execute(
                        "SELECT set_config('app.workspace_id', %s, true)",
                        (_text(bindings[0][0]),),
                    )
                    for table in READABLE_TABLES:
                        policy_name = (
                            "kdo_verification_writer_own_binding"
                            if table == "kdo_verification_workspace_bindings"
                            else "kdo_verification_writer_workspace_scope"
                        )
                        cursor.execute(
                            """SELECT c.relrowsecurity,
                                      c.relforcerowsecurity,
                                      EXISTS (
                                          SELECT 1 FROM pg_policies AS p
                                          WHERE p.schemaname = 'public'
                                            AND p.tablename = c.relname
                                            AND p.policyname = %s
                                            AND p.roles = ARRAY['kdo_verification_writer']::name[]
                                            AND p.cmd IN ('SELECT', 'ALL')
                                            AND p.qual ILIKE '%session_user%'
                                            AND (
                                                (c.relname = 'kdo_verification_workspace_bindings'
                                                 AND p.qual ILIKE '%database_role_name%')
                                                OR
                                                (c.relname <> 'kdo_verification_workspace_bindings'
                                                 AND p.qual ILIKE '%current_setting%'
                                                 AND p.qual ILIKE '%workspace_id%')
                                            )
                                      ),
                                      pg_has_role(session_user, c.relowner, 'member'),
                                      pg_has_role('kdo_verification_writer', c.relowner, 'member')
                               FROM pg_class AS c
                               JOIN pg_namespace AS n ON n.oid = c.relnamespace
                              WHERE n.nspname = 'public' AND c.relname = %s""",
                            (policy_name, table),
                        )
                        state = cursor.fetchone()
                        if (
                            not state
                            or state[0] is not True
                            or state[1] is not True
                            or state[2] is not True
                            or state[3] is True
                            or state[4] is True
                        ):
                            raise WorkspaceTableNotFenced(
                                "verification_table_not_workspace_fenced"
                            )
                        cursor.execute(f"SELECT 1 FROM public.{table} LIMIT 1")
        finally:
            connection.close()

    return {"database": probe}


def _registry_probe(database_url: str) -> Any:
    def probe() -> None:
        import psycopg
        connection = psycopg.connect(
            database_url, connect_timeout=5,
            application_name="kdo-verification-registry-readiness",
        )
        try:
            with connection:
                with connection.cursor() as cursor:
                    assert_read_only_transaction(cursor)
                    cursor.execute("SELECT 1")
                    if cursor.fetchone() != (1,):
                        raise RuntimeError("verification_registry_probe_failed")
        finally:
            connection.close()
    return probe


def _redis_probe(redis_url: str, redis_token: str = "") -> Any:
    def probe() -> None:
        client = _redis_client(redis_url, redis_token)
        try:
            if client.ping() is not True:
                raise RuntimeError("verification_dpop_redis_probe_failed")
        finally:
            client.close()
    return probe


def _reviewer_probe(gateway: Any, caller: str) -> Any:
    def probe() -> None:
        health = gateway.health()
        if not health.get("providers_configured"):
            raise RuntimeError("reviewer_providers_not_configured")
        if not gateway.caller_allowed(caller):
            raise RuntimeError("reviewer_caller_not_allowed")

    return probe


class CanonicalLLMGateway:
    """Lazy handle to the process-wide ``LLMGateway`` singleton.

    The verifier must not build a second gateway or a second orchestrator: that
    would duplicate provider clients and defeat the single-process memory goal.
    Resolution is deferred until the first review or readiness probe, so
    composition itself imports no provider stack and never constructs a
    gateway. ``ai.gateway.get_llm_gateway`` is the canonical owner; the
    Director container binds the same object to its orchestrator during boot.
    """

    def __init__(self, resolver: Callable[[], Any] | None = None) -> None:
        self._resolver = resolver
        self._gateway: Any = None

    def resolve(self) -> Any:
        if self._gateway is None:
            gateway = self._resolver() if self._resolver is not None else None
            if gateway is None:
                from ai.gateway import get_llm_gateway

                gateway = get_llm_gateway()
            if gateway is None:
                raise RuntimeError("verification_canonical_gateway_unavailable")
            self._gateway = gateway
        return self._gateway

    @property
    def resolved(self) -> bool:
        return self._gateway is not None

    async def complete_async_structured(self, prompt: str, **kwargs: Any) -> Any:
        return await self.resolve().complete_async_structured(prompt, **kwargs)

    def health(self) -> dict[str, Any]:
        return self.resolve().health()

    def caller_allowed(self, caller: str) -> bool:
        return self.resolve().caller_allowed(caller)


@dataclass
class VerificationRuntimeComponents:
    """Fully wired verifier adapters for one process.

    The same object can be registered onto the standalone app or the main KDO
    app. Construction opens no connection. ``close`` releases the single
    process-lifetime DPoP replay client; per-request database connections are
    opened and closed inside their adapters. The reviewer gateway is owned by
    the application process (``ai.gateway.get_llm_gateway``), so it is not
    closed here.
    """

    signing_key: VerificationSigningKey
    evidence_source: Any
    reviewer: Any
    record_store: Any
    workload_authenticator: Any
    canonical_task_source: Any
    expected_director_service_id: str
    readiness_probes: dict[str, Any]
    dpop_client: Any = field(default=None, repr=False)
    gateway: Any = field(default=None, repr=False)

    def register_kwargs(self) -> dict[str, Any]:
        return {
            "signing_key": self.signing_key,
            "evidence_source": self.evidence_source,
            "reviewer": self.reviewer,
            "record_store": self.record_store,
            "workload_authenticator": self.workload_authenticator,
            "canonical_task_source": self.canonical_task_source,
            "expected_director_service_id": self.expected_director_service_id,
            "readiness_probes": self.readiness_probes,
        }

    def close(self) -> None:
        closer = getattr(self.dpop_client, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception:
                # Closing process-lifetime resources must never mask shutdown.
                pass


def build_verification_components(
    config: VerificationRuntimeConfig | None = None,
    *,
    gateway: Any = None,
) -> VerificationRuntimeComponents:
    """Compose verifier adapters. Opens no connection and starts no server."""
    settings = config or VerificationRuntimeConfig.from_environment()
    signing_key = settings.signing_key()

    store = PostgresVerificationRecordStore(database_url=settings.database_url)
    task_reader = PostgresMissionTaskReader(database_url=settings.database_url)
    evidence_readers = PostgresEvidenceReaders(database_url=settings.database_url)

    evidence_source = KdoTestingEvidenceSource(
        journal_reader=evidence_readers,
        ledger_reader=evidence_readers,
        max_chain_records=settings.max_chain_records,
    )

    if gateway is None:
        gateway = CanonicalLLMGateway()
    reviewer = KdoIndependentReviewer(
        structured_completer=gateway.complete_async_structured,
        caller=settings.reviewer_caller,
        allowed_providers=settings.reviewer_allowed_providers,
        max_tokens=settings.reviewer_max_tokens,
    )

    token_verifier = WorkloadTokenVerifier(
        issuer=settings.director_token_issuer,
        audience=settings.director_token_audience,
        key_provider=StaticEd25519PublicKeyProvider(
            key_id=settings.director_public_key_id,
            public_key_b64url=settings.director_public_key_b64url,
        ),
    )
    from .registry_reader import PostgresVerificationRegistryReader

    grant_resolver = PostgresDirectorWorkloadGrantResolver(
        PostgresVerificationRegistryReader(
            _psycopg_factory(
                settings.registry_read_database_url,
                application_name="kdo-verification-registry-read",
            )
        )
    )
    dpop_client = _redis_client(settings.dpop_redis_url, settings.dpop_redis_token)
    dpop_verifier = DPoPVerifier(
        RedisDPoPReplayStore(dpop_client),
        token_verifier=token_verifier,
    )
    authenticator = DirectorVerificationWorkloadAuthenticator(
        token_verifier=token_verifier,
        grant_resolver=grant_resolver,
        dpop_verifier=dpop_verifier,
        expected_service_id=settings.expected_director_service_id,
        expected_origin=settings.public_origin,
    )

    probes = dict(_database_probes(settings.database_url))
    probes["registry"] = _registry_probe(settings.registry_read_database_url)
    probes["dpop_redis"] = _redis_probe(settings.dpop_redis_url, settings.dpop_redis_token)
    probes["reviewer"] = _reviewer_probe(gateway, settings.reviewer_caller)

    return VerificationRuntimeComponents(
        signing_key=signing_key,
        evidence_source=evidence_source,
        reviewer=reviewer,
        record_store=store,
        workload_authenticator=authenticator,
        canonical_task_source=DirectorCanonicalTaskSource(task_reader),
        expected_director_service_id=settings.expected_director_service_id,
        readiness_probes=probes,
        dpop_client=dpop_client,
        gateway=gateway,
    )


def create_app_from_environment(
    config: VerificationRuntimeConfig | None = None,
    *,
    gateway: Any = None,
) -> Any:
    """Compose the standalone verifier app. Opens no connection at import time."""
    components = build_verification_components(config, gateway=gateway)
    return create_verification_app(**components.register_kwargs())


def main() -> None:
    import uvicorn

    app = create_app_from_environment()
    uvicorn.run(
        app,
        host=_text(os.getenv("KDO_VERIFICATION_BIND_HOST")) or "127.0.0.1",
        port=int(_text(os.getenv("PORT")) or "8000"),
        log_level="info",
    )


if __name__ == "__main__":
    main()


__all__ = [
    "CanonicalLLMGateway",
    "DATABASE_URL_ENV",
    "DIRECTOR_AUDIENCE_ENV",
    "DIRECTOR_ISSUER_ENV",
    "DIRECTOR_PUBLIC_KEY_ENV",
    "DIRECTOR_PUBLIC_KEY_ID_ENV",
    "DIRECTOR_SERVICE_ID_ENV",
    "DPOP_REDIS_URL_ENV",
    "DPOP_REDIS_TOKEN_ENV",
    "MAX_CHAIN_RECORDS_ENV",
    "PUBLIC_ORIGIN_ENV",
    "READABLE_TABLES",
    "REGISTRY_READ_URL_ENV",
    "REQUIRED_ENVIRONMENT",
    "REVIEWER_CALLER_ENV",
    "REVIEWER_MAX_TOKENS_ENV",
    "REVIEWER_PROVIDERS_ENV",
    "SIGNING_KEY_ID_ENV",
    "SIGNING_PRIVATE_KEY_ENV",
    "StaticEd25519PublicKeyProvider",
    "VERIFIER_ID_ENV",
    "VerificationRuntimeConfig",
    "VerificationRuntimeConfigurationError",
    "UpstashRESTDPoPClient",
    "VerificationRuntimeComponents",
    "build_verification_components",
    "create_app_from_environment",
    "main",
]
