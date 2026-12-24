"""Regression tests for the single-process KDO verifier integration.

These tests prove the properties the process consolidation must preserve:

* verifier routes are served by the parent application object, not a second
  server or subprocess;
* the verifier's own DPoP/workload authentication and workspace scoping still
  gate every route;
* missing or invalid configuration fails closed (503 / not_configured) and never
  yields a successful verification record;
* installation does not add lifespan handlers, and a second install is rejected;
* the process launcher gives the verifier configuration to the web process only.
"""

from __future__ import annotations

import base64
import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services import kdo_process_launcher
from services.director.evidence_verification import (
    VerificationRecord,
    build_verification_record,
    sign_verification_record,
)
from services.verification.api import VerificationCaller
from services.verification.engine import VerificationTask
from services.verification.integration import (
    CONFIGURATION_INVALID,
    NOT_CONFIGURED,
    READY,
    VERIFICATION_ROUTE_PREFIX,
    VerificationIntegrationStatus,
    close_in_process_verification,
    in_process_verification_client,
    install_in_process_verification,
    install_verification_components,
    load_verification_config,
)
from services.verification.key_provider import VerificationSigningKey
from services.verification.runtime import (
    CanonicalLLMGateway,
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
    DPOP_REDIS_TOKEN_ENV,
    VerificationRuntimeComponents,
    VerificationRuntimeConfig,
    build_verification_components,
)
from services.verification.supervisor_health import (
    InProcessVerificationReadinessProbe,
    UnconfiguredVerificationProbe,
)

VERIFIER_ID = "kdo-native-verifier"
DIRECTOR_SERVICE_ID = "kdo-director-service"
PRODUCER_ID = "content-drafter"

POST_TEMPLATE = (
    VERIFICATION_ROUTE_PREFIX
    + "/workspaces/{workspace_id}/missions/{mission_id}/tasks/{task_id}"
)
GET_TEMPLATE = POST_TEMPLATE + "/{verification_id}"


def _signing_key() -> VerificationSigningKey:
    return VerificationSigningKey(
        verifier_id=VERIFIER_ID,
        key_id=VERIFIER_ID,
        private_key=Ed25519PrivateKey.generate(),
    )


def _director_public_key_b64url() -> str:
    from cryptography.hazmat.primitives import serialization

    raw = Ed25519PrivateKey.generate().public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _valid_environment(**overrides) -> dict[str, str]:
    values = {
        VERIFIER_ID_ENV: VERIFIER_ID,
        SIGNING_KEY_ID_ENV: VERIFIER_ID,
        SIGNING_PRIVATE_KEY_ENV: base64.b64encode(b"s" * 32).decode("ascii"),
        DATABASE_URL_ENV: "postgresql://verifier:secret@db.example/kdo",
        DIRECTOR_SERVICE_ID_ENV: DIRECTOR_SERVICE_ID,
        PUBLIC_ORIGIN_ENV: "https://kdo.example.com",
        DIRECTOR_ISSUER_ENV: "kdo-director",
        DIRECTOR_AUDIENCE_ENV: "kdo-verifier",
        DIRECTOR_PUBLIC_KEY_ENV: _director_public_key_b64url(),
        DIRECTOR_PUBLIC_KEY_ID_ENV: "director-key-1",
        REGISTRY_READ_URL_ENV: "postgresql://registry_reader:secret@db.example/kdo",
        DPOP_REDIS_URL_ENV: "https://redis.example",
        DPOP_REDIS_TOKEN_ENV: "upstash-test-token",
    }
    values.update(overrides)
    return values


class FakeGateway:
    def __init__(self, *, configured: bool = True, allowed: bool = True) -> None:
        self._configured = configured
        self._allowed = allowed

    def health(self) -> dict[str, bool]:
        return {"providers_configured": self._configured}

    def caller_allowed(self, caller: str) -> bool:
        return self._allowed

    async def complete_async_structured(self, *args, **kwargs):  # pragma: no cover
        raise AssertionError("reviewer must not run in these tests")


class HeaderAuthenticator:
    """Stand-in for the DPoP authenticator that enforces identity and scope."""

    def __init__(self, *, fail: bool = False, workspace_id: str = "ws-1") -> None:
        self.fail = fail
        self.workspace_id = workspace_id
        self.calls = 0

    async def authenticate(self, request):
        self.calls += 1
        if self.fail:
            raise RuntimeError("verification_workload_credentials_required")
        if request.headers.get("Authorization") != "Bearer good-token":
            raise RuntimeError("verification_workload_credentials_required")
        if not request.headers.get("DPoP"):
            raise RuntimeError("verification_workload_credentials_required")
        required_scope = "verification:request" if request.method == "POST" else "verification:read"
        return VerificationCaller(
            service_id=DIRECTOR_SERVICE_ID,
            workspace_id=self.workspace_id,
            scopes=(required_scope,),
        )


class FakeTaskSource:
    async def load_task(self, *, workspace_id, mission_id, task_id):
        return VerificationTask(
            workspace_id=workspace_id,
            mission_id=mission_id,
            task_id=task_id,
            producer_id=PRODUCER_ID,
            objective="Verify the submitted evidence.",
        )


class FakeStore:
    def __init__(self) -> None:
        self.record: VerificationRecord | None = None
        self.get_calls = 0

    def get(self, **scope):
        self.get_calls += 1
        return self.record


class FakeEngine:
    def __init__(self, key: VerificationSigningKey, *, mode: str = "ok") -> None:
        self.key = key
        self.mode = mode
        self.calls = 0

    async def verify_task(self, *, task, verification_id):
        self.calls += 1
        if self.mode == "raise":
            raise RuntimeError("reviewer unavailable")
        record = self._sign(task, verification_id)
        if self.mode == "wrong_workspace":
            record = build_verification_record(
                verification_id=verification_id,
                workspace_id="ws-other",
                mission_id=task.mission_id,
                task_id=task.task_id,
                verifier_id=self.key.verifier_id,
                producer_id=task.producer_id,
                method="test",
                independent=True,
                evidence_refs=("evidence-1",),
                checked_evidence_hashes=(
                    "sha256:" + hashlib.sha256(b"evidence-1").hexdigest(),
                ),
                result="PASS",
                reason="Should never be accepted.",
            )
            record = sign_verification_record(
                record, self.key.private_key, signer_key_id=self.key.key_id
            )
        return record

    def _sign(self, task, verification_id):
        unsigned = build_verification_record(
            verification_id=verification_id,
            workspace_id=task.workspace_id,
            mission_id=task.mission_id,
            task_id=task.task_id,
            verifier_id=self.key.verifier_id,
            producer_id=task.producer_id,
            method="test",
            independent=True,
            evidence_refs=("evidence-1",),
            checked_evidence_hashes=(
                "sha256:" + hashlib.sha256(b"evidence-1").hexdigest(),
            ),
            result="UNCERTAIN",
            reason="Test reviewer returned an uncertain result.",
        )
        return sign_verification_record(
            unsigned, self.key.private_key, signer_key_id=self.key.key_id
        )


def _components(
    *,
    authenticator=None,
    engine_mode: str = "ok",
    key: VerificationSigningKey | None = None,
    probes: dict | None = None,
):
    key = key or _signing_key()
    authenticator = authenticator or HeaderAuthenticator()
    store = FakeStore()
    engine = FakeEngine(key, mode=engine_mode)
    components = VerificationRuntimeComponents(
        signing_key=key,
        evidence_source=object(),
        reviewer=object(),
        record_store=store,
        workload_authenticator=authenticator,
        canonical_task_source=FakeTaskSource(),
        expected_director_service_id=DIRECTOR_SERVICE_ID,
        readiness_probes=(
            probes
            if probes is not None
            else {
                "database": lambda: None,
                "registry": lambda: None,
                "dpop_redis": lambda: None,
                "reviewer": lambda: None,
            }
        ),
    )
    return components, engine, store, authenticator


AUTH = {"Authorization": "Bearer good-token", "DPoP": "signed-proof"}


def _install_with_fake_engine(app, components, engine, store):
    """Install real routing/auth, then swap in a deterministic engine/store.

    ``install_verification_components`` builds the production engine from the
    supplied adapters. These routing tests replace only the engine and store
    with in-memory fakes; the router, authenticator, authority and record
    validation remain the real ones.
    """
    status = install_verification_components(app, components)
    app.state.kdo_verification_engine = engine
    app.state.kdo_verification_record_store = store
    return status


def test_routes_are_served_by_the_parent_application():
    app = FastAPI()
    components, engine, store, _ = _components()

    status = _install_with_fake_engine(app, components, engine, store)

    assert status.configured is True
    assert status.reason == READY
    assert status.signing_key_id == VERIFIER_ID
    paths = {route.path for route in app.routes}
    assert POST_TEMPLATE in paths
    assert GET_TEMPLATE in paths
    # The parent owns /health/*; the verifier must not add duplicate health routes.
    assert "/health/live" not in paths
    assert "/health/ready" not in paths
    # No startup/shutdown handlers are added by the verifier composition.
    assert app.router.on_startup == []
    assert app.router.on_shutdown == []

    client = TestClient(app)
    response = client.post(
        POST_TEMPLATE.format(workspace_id="ws-1", mission_id="m-1", task_id="t-1"),
        headers=AUTH,
        json={"verification_id": "v-1"},
    )
    assert response.status_code == 201
    assert engine.calls == 1
    assert response.json()["verifier_id"] == VERIFIER_ID
    assert response.json()["workspace_id"] == "ws-1"


def test_installation_starts_no_subprocess_thread_or_second_server(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("in-process installation must not start a process or server")

    import asyncio
    import multiprocessing
    import subprocess

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(multiprocessing, "Process", forbidden)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", forbidden)

    app = FastAPI()
    components, engine, store, _ = _components()
    _install_with_fake_engine(app, components, engine, store)

    client = TestClient(app)
    response = client.post(
        POST_TEMPLATE.format(workspace_id="ws-1", mission_id="m-1", task_id="t-1"),
        headers=AUTH,
        json={"verification_id": "v-1"},
    )
    assert response.status_code == 201
    assert engine.calls == 1


class ReadScopeAuthenticator:
    """Return the correct identity but only the read scope on a POST."""

    async def authenticate(self, request):
        return VerificationCaller(
            service_id=DIRECTOR_SERVICE_ID,
            workspace_id="ws-1",
            scopes=("verification:read",),
        )


def test_auth_and_workspace_scope_are_enforced_in_process():
    app = FastAPI()
    components, engine, store, _ = _components()
    _install_with_fake_engine(app, components, engine, store)
    client = TestClient(app)
    path = POST_TEMPLATE.format(workspace_id="ws-1", mission_id="m-1", task_id="t-1")

    missing = client.post(path, json={"verification_id": "v-1"})
    assert missing.status_code == 401
    assert engine.calls == 0

    valid = client.post(path, headers=AUTH, json={"verification_id": "v-1"})
    assert valid.status_code == 201
    assert engine.calls == 1

    # An authenticated caller bound to a different workspace is rejected.
    app2 = FastAPI()
    components2, engine2, store2, _ = _components(
        authenticator=HeaderAuthenticator(workspace_id="ws-other")
    )
    _install_with_fake_engine(app2, components2, engine2, store2)
    cross = TestClient(app2).post(path, headers=AUTH, json={"verification_id": "v-1"})
    assert cross.status_code == 403
    assert engine2.calls == 0

    # A caller without the request scope cannot create a verification.
    app3 = FastAPI()
    components3, engine3, store3, _ = _components(authenticator=ReadScopeAuthenticator())
    _install_with_fake_engine(app3, components3, engine3, store3)
    no_scope = TestClient(app3).post(path, headers=AUTH, json={"verification_id": "v-1"})
    assert no_scope.status_code == 403
    assert engine3.calls == 0


def test_failed_authenticator_returns_401_not_a_report():
    app = FastAPI()
    components, engine, _, _ = _components(authenticator=HeaderAuthenticator(fail=True))
    install_verification_components(app, components)
    client = TestClient(app)

    response = client.get(
        GET_TEMPLATE.format(
            workspace_id="ws-1", mission_id="m-1", task_id="t-1", verification_id="v-1"
        ),
        headers=AUTH,
    )
    assert response.status_code == 401
    assert engine.calls == 0


def test_engine_failure_is_sanitized_503_never_success():
    app = FastAPI()
    components, engine, store, _ = _components(engine_mode="raise")
    _install_with_fake_engine(app, components, engine, store)
    client = TestClient(app)

    response = client.post(
        POST_TEMPLATE.format(workspace_id="ws-1", mission_id="m-1", task_id="t-1"),
        headers=AUTH,
        json={"verification_id": "v-1"},
    )
    assert response.status_code == 503
    assert response.json() == {"detail": "Independent verification is unavailable"}
    assert "reviewer unavailable" not in response.text


def test_engine_cannot_return_a_successful_record_for_another_workspace():
    app = FastAPI()
    components, engine, store, _ = _components(engine_mode="wrong_workspace")
    _install_with_fake_engine(app, components, engine, store)
    client = TestClient(app)

    response = client.post(
        POST_TEMPLATE.format(workspace_id="ws-1", mission_id="m-1", task_id="t-1"),
        headers=AUTH,
        json={"verification_id": "v-1"},
    )
    # Scope mismatch is refused; a record for ws-other is never returned.
    assert response.status_code in (422, 503)
    assert response.status_code != 201


def test_untrusted_persisted_record_is_rejected_on_idempotent_replay():
    app = FastAPI()
    key = _signing_key()
    components, engine, store, _ = _components(key=key)
    _install_with_fake_engine(app, components, engine, store)

    # Store a record that claims a different verifier identity than the signer.
    other = _signing_key()
    unsigned = build_verification_record(
        verification_id="v-1",
        workspace_id="ws-1",
        mission_id="m-1",
        task_id="t-1",
        verifier_id=other.verifier_id,
        producer_id=PRODUCER_ID,
        method="test",
        independent=True,
        evidence_refs=("evidence-1",),
        checked_evidence_hashes=(
            "sha256:" + hashlib.sha256(b"evidence-1").hexdigest(),
        ),
        result="PASS",
        reason="Forged record.",
    )
    store.record = sign_verification_record(
        unsigned, other.private_key, signer_key_id=other.key_id
    )

    client = TestClient(app)
    response = client.post(
        POST_TEMPLATE.format(workspace_id="ws-1", mission_id="m-1", task_id="t-1"),
        headers=AUTH,
        json={"verification_id": "v-1"},
    )
    assert response.status_code == 422
    assert engine.calls == 0


def test_double_installation_is_rejected_without_duplicating_routes():
    app = FastAPI()
    components, _, _, _ = _components()
    install_verification_components(app, components)
    route_count = len(app.routes)

    second, _, _, _ = _components()
    with pytest.raises(ValueError, match="verification_engine_already_configured"):
        install_verification_components(app, second)
    assert len(app.routes) == route_count


def test_unconfigured_installation_fails_closed():
    app = FastAPI()
    status = install_in_process_verification(app, environ={})

    assert isinstance(status, VerificationIntegrationStatus)
    assert status.configured is False
    assert status.reason == NOT_CONFIGURED
    assert getattr(app.state, "kdo_verification_engine", None) is None
    assert isinstance(app.state.verification_readiness_probe, UnconfiguredVerificationProbe)

    client = TestClient(app)
    response = client.post(
        POST_TEMPLATE.format(workspace_id="ws-1", mission_id="m-1", task_id="t-1"),
        json={"verification_id": "v-1"},
    )
    assert response.status_code == 503
    assert response.json() == {"detail": "Independent verification is unavailable"}

    probe_result = __import__("asyncio").run(app.state.verification_readiness_probe.check())
    assert probe_result["status"] == "not_configured"


def test_invalid_configuration_fails_closed_without_leaking_values():
    secret = base64.b64encode(b"x" * 32).decode("ascii")
    environ = {SIGNING_PRIVATE_KEY_ENV: secret}

    status = install_in_process_verification(FastAPI(), environ=environ)

    assert status.configured is False
    assert status.reason.startswith(CONFIGURATION_INVALID)
    assert VERIFIER_ID_ENV in status.reason  # a missing key name, not a value
    assert secret not in status.reason


def test_valid_environment_composes_real_components_without_connecting():
    app = FastAPI()
    status = install_in_process_verification(
        app, environ=_valid_environment(), gateway=FakeGateway()
    )

    assert status.configured is True
    assert status.signing_key_id == VERIFIER_ID
    assert isinstance(app.state.verification_readiness_probe, InProcessVerificationReadinessProbe)
    assert app.state.verification_components is not None
    paths = {route.path for route in app.routes}
    assert POST_TEMPLATE in paths


def test_load_verification_config_reports_ready_or_reason():
    config, reason = load_verification_config(_valid_environment())
    assert config is not None
    assert reason == READY

    config2, reason2 = load_verification_config({})
    assert config2 is None
    assert reason2 == NOT_CONFIGURED


def test_readiness_probe_reports_unready_and_hides_exception_text():
    def boom():
        raise RuntimeError("postgresql://user:password@db.internal")

    probe = InProcessVerificationReadinessProbe(
        {"database": lambda: None, "reviewer": boom, "secret": lambda: None}
    )
    result = __import__("asyncio").run(probe.check())

    assert result["status"] == "not_ready"
    assert result["checks"] == {"database": "ok", "reviewer": "unavailable"}
    assert "password" not in json.dumps(result)


def test_in_process_client_keeps_the_auth_boundary():
    import asyncio

    app = FastAPI()
    components, engine, store, _ = _components()
    _install_with_fake_engine(app, components, engine, store)

    async def call(headers):
        async with in_process_verification_client(
            app, base_url="https://kdo.example.com"
        ) as client:
            return await client.post(
                POST_TEMPLATE.format(workspace_id="ws-1", mission_id="m-1", task_id="t-1"),
                headers=headers,
                json={"verification_id": "v-1"},
            )

    unauth = asyncio.run(call({}))
    assert unauth.status_code == 401
    assert engine.calls == 0

    ok = asyncio.run(call(AUTH))
    assert ok.status_code == 201
    assert engine.calls == 1


def _main_source() -> str:
    return (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")


def _procfile_lines() -> list[str]:
    return (Path(__file__).resolve().parents[1] / "Procfile").read_text(encoding="utf-8").splitlines()


def test_main_wires_in_process_verifier_and_not_the_loopback_proxy():
    source = _main_source()
    assert "install_in_process_verification(app)" in source
    assert "close_in_process_verification(app)" in source
    assert "register_verification_proxy" not in source
    assert "services.verification.proxy" not in source


def test_main_composes_verifier_after_boot_and_before_yield():
    source = _main_source()
    lifespan_start = source.index("async def lifespan(app: FastAPI):")
    create_app_start = source.index("def create_app() -> FastAPI:")
    install_at = source.index("install_in_process_verification(app)")
    boot_at = source.index("await boot_infrastructure(app, container)")
    yield_at = source.index("        yield", lifespan_start)

    # Composition happens in lifespan, not during module-import-time app assembly.
    assert lifespan_start < install_at < create_app_start
    # The canonical gateway/orchestrator must be booted first.
    assert boot_at < install_at
    # Routes must exist before the app yields to serve traffic.
    assert install_at < yield_at


def test_procfile_no_longer_launches_a_separate_verifier_process():
    lines = _procfile_lines()
    process_lines = [line for line in lines if line and not line.strip().startswith("#")]
    assert all(not line.startswith("verifier:") for line in process_lines)
    assert all("services.verification.process_launcher" not in line for line in process_lines)
    # The web and worker entries remain unchanged in shape.
    assert any(line.startswith("web:") for line in process_lines)
    assert any(line.startswith("worker:") for line in process_lines)


def _mock_root_owned_secret_stat(monkeypatch, secret_file: Path):
    real_stat = Path.stat

    def fake_stat(path, *args, **kwargs):
        if path == secret_file:
            return SimpleNamespace(
                st_size=len(secret_file.read_bytes()),
                st_mode=0o100600,
                st_uid=0,
                st_gid=0,
            )
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", fake_stat)


def _capture_launch(monkeypatch):
    captured: dict[str, object] = {}
    monkeypatch.setattr(kdo_process_launcher.os, "geteuid", lambda: 0)
    monkeypatch.setattr(kdo_process_launcher.os, "setgroups", lambda groups: captured.setdefault("groups", groups))
    monkeypatch.setattr(kdo_process_launcher.os, "setgid", lambda gid: captured.setdefault("gid", gid))
    monkeypatch.setattr(kdo_process_launcher.os, "setuid", lambda uid: captured.setdefault("uid", uid))
    monkeypatch.setattr(kdo_process_launcher.os, "chdir", lambda path: captured.setdefault("cwd", path))
    monkeypatch.setattr(
        kdo_process_launcher.os,
        "execvpe",
        lambda executable, args, env: captured.update(executable=executable, args=args, env=env),
    )
    return captured


def test_web_process_receives_verifier_config_from_the_secret_file(monkeypatch, tmp_path):
    from services.verification import process_launcher

    secret_file = tmp_path / "kdo-verification.json"
    secret_file.write_text(json.dumps(_valid_environment()), encoding="utf-8")
    monkeypatch.setattr(process_launcher, "SECRET_FILE", secret_file)
    _mock_root_owned_secret_stat(monkeypatch, secret_file)
    monkeypatch.setattr(sys, "argv", ["kdo_process_launcher", "web"])
    captured = _capture_launch(monkeypatch)

    kdo_process_launcher.main()

    env = captured["env"]
    assert env[VERIFIER_ID_ENV] == VERIFIER_ID
    assert env[DPOP_REDIS_TOKEN_ENV] == "upstash-test-token"
    assert captured["uid"] == 1000


def test_worker_process_never_receives_verifier_config(monkeypatch, tmp_path):
    from services.verification import process_launcher

    secret_file = tmp_path / "kdo-verification.json"
    secret_file.write_text(json.dumps(_valid_environment()), encoding="utf-8")
    monkeypatch.setattr(process_launcher, "SECRET_FILE", secret_file)
    _mock_root_owned_secret_stat(monkeypatch, secret_file)
    monkeypatch.setattr(sys, "argv", ["kdo_process_launcher", "worker"])
    captured = _capture_launch(monkeypatch)

    kdo_process_launcher.main()

    env = captured["env"]
    assert not any(str(key).startswith("KDO_VERIFICATION_") for key in env)
    assert captured["uid"] == 1003


class _CountingGateway:
    """Minimal stand-in for the process-wide LLMGateway."""

    def __init__(self) -> None:
        self.calls = 0

    async def complete_async_structured(self, prompt, **kwargs):
        self.calls += 1
        return SimpleNamespace(
            ok=True, provider="gemini", model="test", request_id="req-1", data={}
        )

    def health(self) -> dict[str, bool]:
        return {"providers_configured": True}

    def caller_allowed(self, caller: str) -> bool:
        return caller == "verification_reviewer"


def _runtime_config() -> VerificationRuntimeConfig:
    return VerificationRuntimeConfig.from_environment(_valid_environment())


def test_canonical_gateway_resolves_the_process_singleton(monkeypatch):
    import sys
    import types

    sentinel = _CountingGateway()
    fake = types.ModuleType("ai.gateway")
    fake.get_llm_gateway = lambda: sentinel
    monkeypatch.setitem(sys.modules, "ai.gateway", fake)

    adapter = CanonicalLLMGateway()
    assert adapter.resolved is False
    assert adapter.resolve() is sentinel
    assert adapter.resolved is True
    assert adapter.resolve() is sentinel
    # A fallback to LLMGateway() would fail because the fake has no such class.
    assert not hasattr(fake, "LLMGateway")


def test_components_do_not_construct_a_second_gateway(monkeypatch):
    import ai.gateway as gateway_module

    constructed = []
    real = gateway_module.LLMGateway

    class Counting(real):
        def __init__(self) -> None:
            super().__init__()
            constructed.append(self)

    monkeypatch.setattr(gateway_module, "LLMGateway", Counting)
    canonical = gateway_module.get_llm_gateway()

    components = build_verification_components(_runtime_config(), gateway=None)
    try:
        assert constructed == []
        assert isinstance(components.gateway, CanonicalLLMGateway)
        assert components.gateway.resolved is False
        assert components.gateway.resolve() is canonical
        assert constructed == []
    finally:
        components.close()


def test_components_reuse_an_injected_gateway_for_reviewer_and_probe():
    gateway = _CountingGateway()
    components = build_verification_components(_runtime_config(), gateway=gateway)
    try:
        assert components.gateway is gateway
        components.readiness_probes["reviewer"]()
        assert gateway.calls == 0
    finally:
        components.close()


def test_gateway_resolution_is_deferred_until_first_use():
    gateway = _CountingGateway()
    resolver_calls = []

    def resolve():
        resolver_calls.append(1)
        return gateway

    adapter = CanonicalLLMGateway(resolver=resolve)
    components = build_verification_components(_runtime_config(), gateway=adapter)
    try:
        assert resolver_calls == []
        components.readiness_probes["reviewer"]()
        assert resolver_calls == [1]
        components.readiness_probes["reviewer"]()
        assert resolver_calls == [1]
    finally:
        components.close()


def test_close_in_process_verification_is_idempotent():
    class Client:
        def __init__(self) -> None:
            self.closed = 0

        def close(self) -> None:
            self.closed += 1

    client = Client()
    components, _, _, _ = _components()
    components.dpop_client = client

    app = FastAPI()
    install_verification_components(app, components)

    assert close_in_process_verification(app) is True
    assert close_in_process_verification(app) is False
    assert client.closed == 1
    assert app.state.verification_components is None


def test_composition_failure_registers_fail_closed_route(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("provider stack unavailable")

    monkeypatch.setattr(
        "services.verification.runtime.build_verification_components", boom
    )
    app = FastAPI()
    status = install_in_process_verification(app, environ=_valid_environment())

    assert status.configured is False
    assert "composition_failed:RuntimeError" in status.reason
    assert isinstance(app.state.verification_readiness_probe, UnconfiguredVerificationProbe)

    response = TestClient(app).post(
        POST_TEMPLATE.format(workspace_id="ws-1", mission_id="m-1", task_id="t-1"),
        json={"verification_id": "v-1"},
    )
    assert response.status_code == 503
    assert response.json() == {"detail": "Independent verification is unavailable"}


def test_integration_import_does_not_load_runtime_or_gateway():
    import subprocess

    code = (
        "import sys; import services.verification.integration; "
        "print('runtime', 'services.verification.runtime' in sys.modules); "
        "print('gateway', 'ai.gateway' in sys.modules)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(Path(__file__).resolve().parents[1]),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "runtime False" in result.stdout
    assert "gateway False" in result.stdout


def test_launcher_adds_reviewer_caller_without_dropping_others(
    monkeypatch, tmp_path, capsys
):
    from services.verification import process_launcher

    secret_file = tmp_path / "kdo-verification.json"
    secret_file.write_text(json.dumps(_valid_environment()), encoding="utf-8")
    monkeypatch.setattr(process_launcher, "SECRET_FILE", secret_file)
    _mock_root_owned_secret_stat(monkeypatch, secret_file)
    monkeypatch.setenv("LLM_ALLOWED_CALLERS", "content,director")
    monkeypatch.setattr(sys, "argv", ["kdo_process_launcher", "web"])
    captured = _capture_launch(monkeypatch)

    kdo_process_launcher.main()

    assert captured["env"]["LLM_ALLOWED_CALLERS"] == (
        "content,director,verification_reviewer"
    )
    assert "added=verification_reviewer" in capsys.readouterr().out


def test_launcher_does_not_duplicate_or_override_caller_policy(monkeypatch, tmp_path):
    from services.verification import process_launcher

    secret_file = tmp_path / "kdo-verification.json"
    secret_file.write_text(json.dumps(_valid_environment()), encoding="utf-8")
    monkeypatch.setattr(process_launcher, "SECRET_FILE", secret_file)
    _mock_root_owned_secret_stat(monkeypatch, secret_file)
    monkeypatch.setattr(sys, "argv", ["kdo_process_launcher", "web"])
    _capture_launch(monkeypatch)

    monkeypatch.setenv("LLM_ALLOWED_CALLERS", "content,verification_reviewer")
    kdo_process_launcher.main()
    assert kdo_process_launcher.os.environ["LLM_ALLOWED_CALLERS"] == (
        "content,verification_reviewer"
    )

    monkeypatch.setenv("LLM_ALLOWED_CALLERS", "all")
    captured = _capture_launch(monkeypatch)
    kdo_process_launcher.main()
    assert captured["env"]["LLM_ALLOWED_CALLERS"] == "all"

    monkeypatch.delenv("LLM_ALLOWED_CALLERS", raising=False)
    captured = _capture_launch(monkeypatch)
    kdo_process_launcher.main()
    assert "LLM_ALLOWED_CALLERS" not in captured["env"]
