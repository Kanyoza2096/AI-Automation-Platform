from __future__ import annotations

import base64
import json
import io
import logging
from urllib.error import HTTPError
from urllib.parse import urlsplit

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PrivateFormat, NoEncryption

from services.director_workload_identity_client import (
    DirectorWorkloadClient,
    DirectorWorkloadDispatchError,
)


def _seed_b64():
    private = Ed25519PrivateKey.generate()
    raw = private.private_bytes(
        Encoding.Raw, PrivateFormat.Raw, NoEncryption()
    )
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def test_director_workload_client_derives_public_jwk_from_runtime_proof_key():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    assert client.public_jwk["kty"] == "OKP"
    assert client.public_jwk["crv"] == "Ed25519"
    assert len(client.public_jwk["x"]) == 43


@pytest.mark.parametrize(
    "origin",
    [
        "http://kdo.example",
        "https://kdo.example/path",
        "https://user:password@kdo.example",
        "https://kdo.example?token=unsafe",
    ],
)
def test_director_workload_client_rejects_untrusted_origin(origin):
    with pytest.raises(DirectorWorkloadDispatchError):
        DirectorWorkloadClient(
            origin=origin,
            workspace_id="workspace-a",
            agent_id="director-agent-a",
            private_key_b64=_seed_b64(),
        )


def test_director_workload_client_rejects_invalid_private_seed():
    with pytest.raises(DirectorWorkloadDispatchError, match="proof_key_invalid"):
        DirectorWorkloadClient(
            origin="https://kdo.example",
            workspace_id="workspace-a",
            agent_id="director-agent-a",
            private_key_b64="not-a-valid-ed25519-seed",
        )


def test_director_workload_proof_is_bound_to_token_and_exact_uri():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    proof = client._proof(
        method="POST",
        uri="https://kdo.example/director/missions/mission-a/orchestration/worker-wave",
        nonce="one-time-resource-nonce",
        access_token="header.payload.signature",
    )
    header, claims, signature = proof.split(".")
    assert header and signature
    import json
    decoded = base64.urlsafe_b64decode(claims + "=" * ((4 - len(claims) % 4) % 4))
    payload = json.loads(decoded)
    assert payload["htm"] == "POST"
    assert payload["htu"] == "https://kdo.example/director/missions/mission-a/orchestration/worker-wave"
    assert payload["nonce"] == "one-time-resource-nonce"
    assert payload["ath"]


def test_director_workload_dispatch_runs_task_waves_in_dependency_order():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    calls = []

    def fake_authorized_post(path, body):
        calls.append((path, body))
        if path.endswith("/swarm/assess"):
            return {
                "spawned_agents": ["agent-draft", "agent-research"],
                "agents": {
                    "agent-draft": {"task_id": "task-draft", "status": "spawned"},
                    "agent-research": {"task_id": "task-research", "status": "spawned"},
                },
            }
        if path.endswith("/worker-wave"):
            return {"status": "completed", "results": [{"agent_id": body["agent_ids"][0], "status": "completed"}]}
        return {"status": "completed", "results": [{"status": "completed"}]}

    client._authorized_post = fake_authorized_post
    persisted_roster = [
        {
            "agent_id": "agent-research",
            "task_id": "task-research",
            "engine_id": "content_intelligence",
            "capability": "research.analyze",
            "role": "Researcher",
            "priority": 10,
            "estimated_tokens": 500,
        },
        {
            "agent_id": "agent-draft",
            "task_id": "task-draft",
            "engine_id": "content_drafting",
            "capability": "content.draft_text",
            "role": "Drafter",
            "priority": 8,
            "estimated_tokens": 500,
        },
    ]
    result = client.dispatch_mission(
        mission_id="mission-a",
        task_ids=["task-draft", "task-research"],
        correlation_id="correlation-a",
        request_id="request-a",
        task_dependencies={
            "task-draft": ["task-research"],
            "task-research": [],
        },
        candidate_assignments=persisted_roster,
        complexity_score=0.55,
    )

    assess_body = next(body for path, body in calls if path.endswith("/swarm/assess"))
    assert assess_body["candidate_assignments"] == persisted_roster
    assert assess_body["complexity_score"] == 0.55
    wave_calls = [body for path, body in calls if path.endswith("/worker-wave")]
    assert [body["agent_ids"] for body in wave_calls] == [
        ["agent-research"],
        ["agent-draft"],
    ]
    assert result["status"] == "dispatched"



def test_director_workload_dispatch_holds_incomplete_task_without_specialist():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    wave_calls = []

    def fake_authorized_post(path, body):
        if path.endswith("/swarm/assess"):
            return {"spawned_agents": [], "agents": {}}
        if path.endswith("/worker-wave"):
            wave_calls.append(body)
            raise AssertionError("worker-wave must not run without active specialists")
        raise AssertionError(path)

    client._authorized_post = fake_authorized_post
    result = client.dispatch_mission(
        mission_id="mission-a",
        task_ids=["task-a"],
        correlation_id="correlation-a",
        request_id="request-a",
        task_dependencies={"task-a": []},
        candidate_assignments=[{
            "agent_id": "agent-a",
            "task_id": "task-a",
            "engine_id": "content_intelligence",
            "capability": "research.analyze",
            "role": "Researcher",
            "priority": 10,
            "estimated_tokens": 500,
        }],
        complexity_score=0.4,
    )
    assert result["status"] == "blocked_no_active_specialist"
    assert result["blocked_task_ids"] == ["task-a"]
    assert result["stop_reason"] == "director_workload_assessment_spawned_no_specialists"
    assert result["worker_waves"] == []
    assert wave_calls == []
    assert result["external_actions_permitted"] is False
    assert result["canonical_task_state_changed"] is False

@pytest.mark.parametrize(
    ("detail", "safe_code"),
    [
        ("Workload proof nonce service is unavailable", "workload_nonce_service_unavailable"),
        ("Live workload grant verification is unavailable", "workload_grant_verification_unavailable"),
        ("Director workload identity is not configured or available", "workload_runtime_unavailable"),
    ],
)
def test_director_workload_client_maps_known_503_details_to_safe_codes(
    monkeypatch, detail, safe_code
):
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )

    def reject(request, timeout):
        body = ('{"detail":"' + detail + '"}').encode("utf-8")
        raise HTTPError(request.full_url, 503, "Service Unavailable", {}, io.BytesIO(body))

    monkeypatch.setattr(
        "services.director_workload_identity_client.urlopen", reject
    )
    with pytest.raises(DirectorWorkloadDispatchError, match=safe_code):
        client._post("/director/workload/nonce", {"workspace_id": "workspace-a"})



@pytest.mark.parametrize(
    ("response_body", "safe_code"),
    [
        ('{"status":"starting","message":"Application is still initializing. Please retry."}', "starting"),
        ('{"detail":"workload_authentication_unavailable"}', "workload_authentication_unavailable"),
    ],
)
def test_director_workload_client_exposes_only_safe_machine_code_from_gateway_503(
    monkeypatch, response_body, safe_code
):
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )

    def reject(request, timeout):
        raise HTTPError(
            request.full_url, 503, "Service Unavailable", {},
            io.BytesIO(response_body.encode("utf-8")),
        )

    monkeypatch.setattr(
        "services.director_workload_identity_client.urlopen", reject
    )
    with pytest.raises(DirectorWorkloadDispatchError, match=safe_code):
        client._post("/director/workload/nonce", {"workspace_id": "workspace-a"})


@pytest.mark.parametrize(
    ("detail", "safe_code"),
    [
        (
            "A verified Director publish-handoff grant is required",
            "publish_handoff_scope_not_granted",
        ),
        (
            "Exactly one completed brand-scoped Knowledge Base source is required",
            "knowledge_source_invalid",
        ),
        (
            "Brand is inactive or publication is disabled",
            "brand_publication_disabled",
        ),
        (
            "Canonical publish handoff could not be queued",
            "canonical_publish_handoff_failed",
        ),
        (
            "A trusted workspace identity is required",
            "trusted_workspace_identity_required",
        ),
        (
            "Another publish handoff for this brand is already being admitted",
            "publish_handoff_lock_conflict",
        ),
    ],
)
def test_director_publish_handoff_rejections_expose_only_stable_reason_codes(
    monkeypatch, detail, safe_code
):
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )

    def reject(request, timeout):
        body = json.dumps({"detail": detail}).encode("utf-8")
        raise HTTPError(request.full_url, 409, "Conflict", {}, io.BytesIO(body))

    monkeypatch.setattr(
        "services.director_workload_identity_client.urlopen", reject
    )
    with pytest.raises(DirectorWorkloadDispatchError) as caught:
        client._post(
            "/director/missions/mission-a/orchestration/publish/handoff", {}
        )
    assert str(caught.value).endswith(":" + safe_code)
    assert detail not in str(caught.value)
    assert "mission-a" not in str(caught.value)


def test_director_workload_client_does_not_expose_untrusted_response_text(monkeypatch):
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )

    def reject(request, timeout):
        body = '{"detail":"secret token abc123 must not be exposed"}'.encode()
        raise HTTPError(request.full_url, 503, "Service Unavailable", {}, io.BytesIO(body))

    monkeypatch.setattr(
        "services.director_workload_identity_client.urlopen", reject
    )
    with pytest.raises(DirectorWorkloadDispatchError) as caught:
        client._post("/director/workload/nonce", {"workspace_id": "workspace-a"})
    assert str(caught.value).endswith(":request_rejected")
    assert "abc123" not in str(caught.value)



@pytest.mark.parametrize(
    ("response_body", "safe_code"),
    [
        (b"<!doctype html><html><body>503 unavailable</body></html>", "non_json_html_response"),
        (b"upstream unavailable", "non_json_response"),
        (b"", "empty_response_body"),
    ],
)
def test_director_workload_client_classifies_non_json_http_errors_without_body_leak(
    monkeypatch, response_body, safe_code
):
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )

    def reject(request, timeout):
        raise HTTPError(
            request.full_url, 503, "Service Unavailable", {},
            io.BytesIO(response_body),
        )

    monkeypatch.setattr(
        "services.director_workload_identity_client.urlopen", reject
    )
    with pytest.raises(DirectorWorkloadDispatchError) as caught:
        client._post("/director/workload/nonce", {"workspace_id": "workspace-a"})
    assert str(caught.value).endswith(":" + safe_code)
    assert "upstream unavailable" not in str(caught.value)
    assert "503 unavailable" not in str(caught.value)



def test_director_workload_client_uses_loopback_transport_but_keeps_public_proof_origin(
    monkeypatch,
):
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        transport_origin="http://127.0.0.1:10000",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    captured = {}

    def accept(request, timeout):
        captured["url"] = request.full_url
        captured["timeout"] = timeout
        return io.BytesIO(b'{"status":"ok"}')

    monkeypatch.setattr(
        "services.director_workload_identity_client.urlopen", accept
    )
    assert client._post("/director/workload/nonce", {"workspace_id": "workspace-a"}) == {
        "status": "ok"
    }
    assert captured["url"] == "http://127.0.0.1:10000/director/workload/nonce"
    assert client.origin == "https://kdo.example"
    assert client.transport_origin == "http://127.0.0.1:10000"
    proof = client._proof(
        method="POST",
        uri=client.origin + "/director/missions/mission-a/orchestration/worker-wave",
        nonce="resource-nonce",
        access_token="header.payload.signature",
    )
    _, claims, _ = proof.split(".")
    decoded = base64.urlsafe_b64decode(claims + "=" * ((4 - len(claims) % 4) % 4))
    assert json.loads(decoded)["htu"] == (
        "https://kdo.example/director/missions/mission-a/orchestration/worker-wave"
    )


@pytest.mark.parametrize(
    "transport_origin",
    [
        "http://example.com:10000",
        "https://127.0.0.1:10000",
        "http://127.0.0.1:10000/private",
        "http://user:pass@127.0.0.1:10000",
        "http://127.0.0.1:10000?token=unsafe",
    ],
)
def test_director_workload_client_rejects_non_loopback_transport(transport_origin):
    with pytest.raises(DirectorWorkloadDispatchError, match="loopback_transport_origin_required"):
        DirectorWorkloadClient(
            origin="https://kdo.example",
            transport_origin=transport_origin,
            workspace_id="workspace-a",
            agent_id="director-agent-a",
            private_key_b64=_seed_b64(),
        )


def test_director_workload_client_reads_optional_loopback_transport_from_environment(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_PUBLIC_ORIGIN", "https://kdo.example")
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_TRANSPORT_ORIGIN", "http://127.0.0.1:10000")
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_AGENT_ID", "director-agent-a")
    monkeypatch.setenv("KDO_DIRECTOR_AGENT_PROOF_KEY_B64", _seed_b64())

    client = DirectorWorkloadClient.from_environment(workspace_id="workspace-a")

    assert client.origin == "https://kdo.example"
    assert client.transport_origin == "http://127.0.0.1:10000"


def test_director_workload_client_defaults_to_director_mount():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    calls = []

    def fake_post(path, body, *, authorization=None, proof=None):
        calls.append(path)
        if path == "/director/workload/nonce":
            return {
                "nonce": "n",
                "token_endpoint_uri": "https://kdo.example/director/workload/token",
                "purpose": "issuance",
            }
        if path == "/director/workload/token":
            return {
                "access_token": "signed.jwt.token",
                "token_type": "DPoP",
                "expires_in": 300,
                "scope": ["director:read", "director:swarm"],
            }
        raise AssertionError(path)

    client._post = fake_post
    assert client.mount_path == "/director"
    assert client._access_token() == "signed.jwt.token"
    assert calls == ["/director/workload/nonce", "/director/workload/token"]


def test_director_workload_client_supports_alternate_mount_for_token_and_renewal():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
        mount_path="/api/director/",
    )
    calls = []

    def fake_post(path, body, *, authorization=None, proof=None):
        calls.append(path)
        if path == "/api/director/workload/nonce":
            return {
                "nonce": "n",
                "token_endpoint_uri": "https://kdo.example/api/director/workload/token",
                "purpose": "issuance",
            }
        if path == "/api/director/workload/token":
            return {
                "access_token": "signed.jwt.token",
                "token_type": "DPoP",
                "expires_in": 300,
                "scope": ["director:read", "director:swarm"],
            }
        if path == "/api/director/workload/session-renewal-nonce":
            return _renewal_challenge(
                uri="https://kdo.example/api/director/workload/session-renewal"
            )
        if path == "/api/director/workload/session-renewal":
            return _renewal_receipt()
        raise AssertionError(path)

    client._post = fake_post
    assert client.mount_path == "/api/director"
    assert client._access_token() == "signed.jwt.token"
    client.renew_session()
    assert calls == [
        "/api/director/workload/nonce",
        "/api/director/workload/token",
        "/api/director/workload/session-renewal-nonce",
        "/api/director/workload/session-renewal",
    ]


@pytest.mark.parametrize(
    "token_endpoint_uri",
    [
        "http://kdo.example/api/director/workload/token",
        "https://attacker.example/api/director/workload/token",
        "https://kdo.example/director/workload/token",
        "https://kdo.example/api/director/workload/token?x=1",
        "https://kdo.example/api/director/other/token",
    ],
)
def test_director_workload_client_rejects_foreign_token_endpoint_under_alternate_mount(
    token_endpoint_uri,
):
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
        mount_path="/api/director",
    )

    def fake_post(path, body, *, authorization=None, proof=None):
        if path == "/api/director/workload/nonce":
            return {
                "nonce": "n",
                "token_endpoint_uri": token_endpoint_uri,
                "purpose": "issuance",
            }
        raise AssertionError(path)

    client._post = fake_post
    with pytest.raises(DirectorWorkloadDispatchError, match="token_endpoint_untrusted"):
        client._access_token()


@pytest.mark.parametrize(
    "renewal_uri",
    [
        "http://kdo.example/api/director/workload/session-renewal",
        "https://attacker.example/api/director/workload/session-renewal",
        "https://kdo.example/director/workload/session-renewal",
        "https://kdo.example/api/director/workload/session-renewal?x=1",
        "https://kdo.example/api/director/other/session-renewal",
    ],
)
def test_director_workload_client_rejects_foreign_renewal_endpoint_under_alternate_mount(
    renewal_uri,
):
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
        mount_path="/api/director",
    )

    def fake_post(path, body, *, authorization=None, proof=None):
        if path == "/api/director/workload/session-renewal-nonce":
            return _renewal_challenge(uri=renewal_uri)
        raise AssertionError(path)

    client._post = fake_post
    with pytest.raises(
        DirectorWorkloadDispatchError, match="session_renewal_endpoint_untrusted"
    ):
        client.renew_session()


@pytest.mark.parametrize(
    "mount_path",
    [
        "https://kdo.example/director",
        "/director?token=unsafe",
        "/director/../admin",
        "/director//admin",
        "/director path",
        "/director\\admin",
    ],
)
def test_director_workload_client_rejects_untrusted_mount_path(mount_path):
    with pytest.raises(DirectorWorkloadDispatchError, match="mount_path_invalid"):
        DirectorWorkloadClient(
            origin="https://kdo.example",
            workspace_id="workspace-a",
            agent_id="director-agent-a",
            private_key_b64=_seed_b64(),
            mount_path=mount_path,
        )


def test_director_workload_client_reads_mount_path_from_environment(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_PUBLIC_ORIGIN", "https://kdo.example")
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_AGENT_ID", "director-agent-a")
    monkeypatch.setenv("KDO_DIRECTOR_AGENT_PROOF_KEY_B64", _seed_b64())
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_MOUNT_PATH", "/api/director")

    client = DirectorWorkloadClient.from_environment(workspace_id="workspace-a")

    assert client.mount_path == "/api/director"


def test_director_workload_wave_idempotency_is_stable_per_task_and_agent_batch():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    current_agent = {"id": "agent-original"}
    wave_prefixes = []

    def fake_authorized_post(path, body):
        if path.endswith("/swarm/assess"):
            agent_id = current_agent["id"]
            return {
                "spawned_agents": [agent_id],
                "agents": {agent_id: {"task_id": "task-a", "status": "spawned"}},
            }
        if path.endswith("/worker-wave"):
            wave_prefixes.append(body["idempotency_prefix"])
            return {"status": "completed"}
        return {"status": "partial"}

    client._authorized_post = fake_authorized_post
    args = {
        "mission_id": "mission-a",
        "task_ids": ["task-a"],
        "correlation_id": "correlation-a",
        "request_id": "request-a",
        "task_dependencies": {"task-a": []},
        "candidate_assignments": None,
        "complexity_score": 0.4,
    }

    client.dispatch_mission(**args)
    first = wave_prefixes[-1]
    current_agent["id"] = "agent-retry"
    client.dispatch_mission(**args)
    second = wave_prefixes[-1]
    client.dispatch_mission(**args)
    third = wave_prefixes[-1]

    assert first != second
    assert second == third


def test_director_workload_dispatch_skips_tasks_with_completed_contributions():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    calls = []

    def fake_authorized_post(path, body):
        calls.append((path, body))
        if path.endswith("/swarm/assess"):
            return {
                "spawned_agents": ["agent-task-b"],
                "agents": {
                    "agent-task-a": {
                        "task_id": "task-a",
                        "status": "completed",
                        "contribution": {"status": "completed"},
                    },
                    "agent-task-b": {
                        "task_id": "task-b",
                        "status": "spawned",
                    },
                },
            }
        return {
            "status": "completed",
            "results": [{"agent_id": "agent-task-b", "status": "completed"}],
        }

    client._authorized_post = fake_authorized_post
    result = client.dispatch_mission(
        mission_id="mission-a",
        task_ids=["task-a", "task-b"],
        correlation_id="correlation-a",
        request_id="request-a",
        task_dependencies={"task-a": [], "task-b": ["task-a"]},
        candidate_assignments=None,
        complexity_score=0.4,
    )

    wave_calls = [body for path, body in calls if path.endswith("/worker-wave")]
    assert len(wave_calls) == 1
    assert wave_calls[0]["agent_ids"] == ["agent-task-b"]
    assert result["status"] == "dispatched"


def test_director_workload_dispatch_does_not_run_dependent_task_without_active_prerequisite():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )

    def fake_authorized_post(path, body):
        if path.endswith("/swarm/assess"):
            return {
                "spawned_agents": ["agent-task-b"],
                "agents": {
                    "agent-task-a": {
                        "task_id": "task-a",
                        "status": "completed",
                        "contribution": {"status": "unavailable"},
                    },
                    "agent-task-b": {
                        "task_id": "task-b",
                        "status": "spawned",
                    },
                },
            }
        raise AssertionError("Dependent task must not be dispatched without its prerequisite")

    client._authorized_post = fake_authorized_post
    result = client.dispatch_mission(
        mission_id="mission-a",
        task_ids=["task-a", "task-b"],
        correlation_id="correlation-a",
        request_id="request-a",
        task_dependencies={"task-a": [], "task-b": ["task-a"]},
        candidate_assignments=None,
        complexity_score=0.4,
    )

    assert result["status"] == "blocked_no_active_specialist"
    assert result["stop_reason"] == "director_workload_task_without_active_specialist"
    assert result["blocked_task_ids"] == ["task-a"]
    assert result["worker_waves"] == []
    assert result["external_actions_permitted"] is False
    assert result["canonical_task_state_changed"] is False


def test_director_workload_dispatch_acknowledges_all_completed_mission_tasks():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )

    def fake_authorized_post(path, body):
        if path.endswith("/advisory/finalize"):
            return {"status": "partial", "phase": "review"}
        assert path.endswith("/swarm/assess")
        return {
            "spawned_agents": [],
            "agents": {
                "agent-task-a": {
                    "task_id": "task-a",
                    "status": "completed",
                    "contribution": {"status": "completed"},
                }
            },
        }

    client._authorized_post = fake_authorized_post
    result = client.dispatch_mission(
        mission_id="mission-a",
        task_ids=["task-a"],
        correlation_id="correlation-a",
        request_id="request-a",
        task_dependencies={"task-a": []},
        candidate_assignments=None,
        complexity_score=0.4,
    )

    assert result["status"] == "already_completed"
    assert result["worker_waves"] == []


def _renewal_challenge(*, uri="https://kdo.example/director/workload/session-renewal"):
    return {
        "nonce": "renewal-once",
        "purpose": "session_renewal",
        "renewal_endpoint_uri": uri,
        "session_ttl_seconds": 28800,
    }


def _renewal_receipt(**overrides):
    from datetime import datetime, timedelta, timezone

    receipt = {
        "status": "active",
        "workspace_id": "workspace-a",
        "agent_id": "director-agent-a",
        "session_id": "wds-new",
        "environment": "production",
        "expires_at": (datetime.now(timezone.utc) + timedelta(hours=8)).isoformat(),
        "key_expires_at": None,
        "session_reused": False,
        "granted_scopes": ["director:read", "director:dispatch", "director:swarm"],
        "authority_added": False,
        "renewal_source": "director_workload_self_renewal",
    }
    receipt.update(overrides)
    return receipt


def test_director_client_renews_only_after_no_active_session_and_retries_issuance_once():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    calls = []

    def fake_post(path, body, *, authorization=None, proof=None):
        calls.append((path, dict(body), authorization, proof))
        if path == "/director/workload/nonce" and sum(1 for c in calls if c[0] == path) == 1:
            raise DirectorWorkloadDispatchError(
                "director_workload_http_rejected:/director/workload/nonce:403:no_active_registered_workload_grant"
            )
        if path == "/director/workload/session-renewal-nonce":
            return _renewal_challenge()
        if path == "/director/workload/session-renewal":
            assert body["possession_proof"]
            assert body["session_ttl_seconds"] == 28800
            assert body["workspace_id"] == "workspace-a"
            assert body["agent_id"] == "director-agent-a"
            # The renewal proof is bound to the exact renewal URI, not a token.
            _, claims, _ = body["possession_proof"].split(".")
            decoded = json.loads(
                base64.urlsafe_b64decode(claims + "=" * ((4 - len(claims) % 4) % 4))
            )
            assert decoded["htm"] == "POST"
            assert decoded["htu"] == "https://kdo.example/director/workload/session-renewal"
            assert "ath" not in decoded
            return _renewal_receipt()
        if path == "/director/workload/nonce":
            return {
                "nonce": "fresh-issuance",
                "token_endpoint_uri": "https://kdo.example/director/workload/token",
                "purpose": "issuance",
            }
        if path == "/director/workload/token":
            assert body["requested_scopes"] == ["director:read", "director:swarm"]
            return {
                "access_token": "signed.jwt.token",
                "token_type": "DPoP",
                "expires_in": 300,
                "scope": ["director:read", "director:swarm"],
            }
        raise AssertionError(path)

    client._post = fake_post
    assert client._access_token() == "signed.jwt.token"
    paths = [call[0] for call in calls]
    assert paths.count("/director/workload/session-renewal-nonce") == 1
    assert paths.count("/director/workload/session-renewal") == 1
    assert paths.count("/director/workload/nonce") == 2
    assert paths.count("/director/workload/token") == 1


def test_director_client_does_not_renew_for_unrelated_403():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    calls = []

    def fake_post(path, body, *, authorization=None, proof=None):
        calls.append(path)
        raise DirectorWorkloadDispatchError(
            "director_workload_http_rejected:/director/workload/nonce:403:workload_scope_not_granted"
        )

    client._post = fake_post
    with pytest.raises(DirectorWorkloadDispatchError):
        client._access_token()
    assert calls == ["/director/workload/nonce"]


@pytest.mark.parametrize(
    "error",
    [
        "director_workload_http_rejected:/director/workload/nonce:401:no_active_registered_workload_grant",
        "director_workload_http_rejected:/director/workload/nonce:502:no_active_registered_workload_grant",
        "director_workload_http_rejected:/director/workload/nonce:502:non_json_html_response",
        "director_workload_http_rejected:/director/workload/nonce:403:no_active_registered_workload_grant_extra",
    ],
)
def test_director_client_does_not_treat_gateway_401_403_502_as_expired_session(error):
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    calls = []

    def fake_post(path, body, *, authorization=None, proof=None):
        calls.append(path)
        raise DirectorWorkloadDispatchError(error)

    client._post = fake_post
    with pytest.raises(DirectorWorkloadDispatchError):
        client._access_token()
    assert calls == ["/director/workload/nonce"]


def test_director_client_renews_at_most_once_then_fails_closed():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    calls = []

    def fake_post(path, body, *, authorization=None, proof=None):
        calls.append(path)
        if path == "/director/workload/nonce":
            raise DirectorWorkloadDispatchError(
                "director_workload_http_rejected:/director/workload/nonce:403:no_active_registered_workload_grant"
            )
        if path == "/director/workload/session-renewal-nonce":
            return _renewal_challenge()
        if path == "/director/workload/session-renewal":
            return _renewal_receipt()
        raise AssertionError(path)

    client._post = fake_post
    with pytest.raises(DirectorWorkloadDispatchError, match="no_active_registered_workload_grant"):
        client._access_token()
    assert calls.count("/director/workload/nonce") == 2
    assert calls.count("/director/workload/session-renewal-nonce") == 1
    assert calls.count("/director/workload/session-renewal") == 1


@pytest.mark.parametrize(
    "uri",
    [
        "http://kdo.example/director/workload/session-renewal",
        "https://attacker.example/director/workload/session-renewal",
        "https://kdo.example/director/workload/session-renewal?x=1",
        "https://kdo.example/other/workload/session-renewal",
    ],
)
def test_director_client_rejects_untrusted_renewal_endpoint(uri):
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    calls = []

    def fake_post(path, body, *, authorization=None, proof=None):
        calls.append(path)
        if path == "/director/workload/nonce":
            raise DirectorWorkloadDispatchError(
                "director_workload_http_rejected:/director/workload/nonce:403:no_active_registered_workload_grant"
            )
        if path == "/director/workload/session-renewal-nonce":
            return _renewal_challenge(uri=uri)
        raise AssertionError(path)

    client._post = fake_post
    with pytest.raises(DirectorWorkloadDispatchError, match="renewal_endpoint_untrusted"):
        client._access_token()
    assert "/director/workload/session-renewal" not in calls


@pytest.mark.parametrize(
    "overrides",
    [
        {"workspace_id": "workspace-b"},
        {"agent_id": "director-other"},
        {"granted_scopes": ["director:read", "director:swarm", "director:publish"]},
        {"granted_scopes": ["director:read", "director:swarm"]},
        {"authority_added": True},
        {"status": "inactive"},
        {"session_id": ""},
        {"environment": ""},
        {"key_expires_at": "2099-01-01T00:00:00+00:00"},
        {"expires_at": None},
        {"expires_at": "not-a-timestamp"},
        {"expires_at": "2000-01-01T00:00:00+00:00"},
        {"renewal_source": "other"},
        {"session_reused": "yes"},
    ],
)
def test_director_client_rejects_invalid_renewal_response(overrides):
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )

    def fake_post(path, body, *, authorization=None, proof=None):
        if path == "/director/workload/nonce":
            raise DirectorWorkloadDispatchError(
                "director_workload_http_rejected:/director/workload/nonce:403:no_active_registered_workload_grant"
            )
        if path == "/director/workload/session-renewal-nonce":
            return _renewal_challenge()
        if path == "/director/workload/session-renewal":
            return _renewal_receipt(**overrides)
        raise AssertionError(path)

    client._post = fake_post
    with pytest.raises(DirectorWorkloadDispatchError, match="renewal_response_invalid"):
        client._access_token()


def test_director_client_cached_token_after_expiry_renews_once_and_retries_resource_nonce():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    client._token = "cached.jwt.token"
    client._token_expires_at = 10**12
    calls = []

    def fake_post(path, body, *, authorization=None, proof=None):
        calls.append((path, authorization, proof))
        if path == "/director/workload/resource-nonce":
            if sum(1 for c in calls if c[0] == path) == 1:
                raise DirectorWorkloadDispatchError(
                    "director_workload_http_rejected:/director/workload/resource-nonce:403:no_active_registered_workload_grant"
                )
            return {"nonce": "resource-nonce", "purpose": "resource"}
        if path == "/director/workload/nonce":
            if sum(1 for c in calls if c[0] == path) == 1:
                raise DirectorWorkloadDispatchError(
                    "director_workload_http_rejected:/director/workload/nonce:403:no_active_registered_workload_grant"
                )
            return {
                "nonce": "issuance-nonce",
                "token_endpoint_uri": "https://kdo.example/director/workload/token",
                "purpose": "issuance",
            }
        if path == "/director/workload/session-renewal-nonce":
            return _renewal_challenge()
        if path == "/director/workload/session-renewal":
            return _renewal_receipt()
        if path == "/director/workload/token":
            return {
                "access_token": "fresh.jwt.token",
                "token_type": "DPoP",
                "expires_in": 300,
                "scope": ["director:read", "director:swarm"],
            }
        if path == "/director/missions/mission-a/orchestration/swarm/assess":
            assert authorization == "DPoP fresh.jwt.token"
            assert proof
            return {"status": "accepted"}
        raise AssertionError(path)

    client._post = fake_post
    result = client._authorized_post(
        "/director/missions/mission-a/orchestration/swarm/assess", {"task_ids": ["t"]}
    )
    assert result == {"status": "accepted"}
    paths = [call[0] for call in calls]
    assert paths.count("/director/workload/session-renewal") == 1
    assert paths.count("/director/workload/resource-nonce") == 2
    assert paths.count("/director/workload/nonce") == 2


def test_director_client_resource_nonce_second_expiry_fails_closed_without_endless_retry():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    client._token = "cached.jwt.token"
    client._token_expires_at = 10**12
    calls = []

    def fake_post(path, body, *, authorization=None, proof=None):
        calls.append(path)
        if path == "/director/workload/resource-nonce":
            # Every resource-nonce attempt reports the expired session, even
            # after the bounded renewal and token re-acquisition succeed.
            raise DirectorWorkloadDispatchError(
                "director_workload_http_rejected:/director/workload/resource-nonce:403:no_active_registered_workload_grant"
            )
        if path == "/director/workload/nonce":
            if sum(1 for c in calls if c == path) == 1:
                raise DirectorWorkloadDispatchError(
                    "director_workload_http_rejected:/director/workload/nonce:403:no_active_registered_workload_grant"
                )
            return {
                "nonce": "issuance-nonce",
                "token_endpoint_uri": "https://kdo.example/director/workload/token",
                "purpose": "issuance",
            }
        if path == "/director/workload/session-renewal-nonce":
            return _renewal_challenge()
        if path == "/director/workload/session-renewal":
            return _renewal_receipt()
        if path == "/director/workload/token":
            return {
                "access_token": "fresh.jwt.token",
                "token_type": "DPoP",
                "expires_in": 300,
                "scope": ["director:read", "director:swarm"],
            }
        raise AssertionError(path)

    client._post = fake_post
    with pytest.raises(DirectorWorkloadDispatchError, match="no_active_registered_workload_grant"):
        client._authorized_post("/director/missions/m/swarm/assess", {})
    # One bounded renewal; the second resource-nonce rejection is final.
    assert calls.count("/director/workload/session-renewal") == 1
    assert calls.count("/director/workload/nonce") == 2
    assert calls.count("/director/workload/resource-nonce") == 2
    assert "/director/missions/m/swarm/assess" not in calls


# ── Proactive Director workload session renewal ───────────────────────────────
import random as _random
import threading as _threading
import time as _time

from services.director_workload_identity_client import (
    DirectorWorkloadSessionManager,
    get_director_workload_session_manager,
    stop_director_workload_session_managers,
)


class _FakeSessionClient:
    def __init__(self, expiry, *, next_expiry=None, fail=None, renew_delay=0.0):
        self.session_expires_at = expiry
        self.next_expiry = next_expiry
        self.fail = fail
        self.renew_delay = renew_delay
        self.renew_calls = 0
        self._lock = _threading.Lock()

    def renew_session(self):
        with self._lock:
            self.renew_calls += 1
        if self.renew_delay:
            _time.sleep(self.renew_delay)
        if self.fail is not None:
            raise self.fail
        if self.next_expiry is not None:
            self.session_expires_at = self.next_expiry


def _manager(client, **kwargs):
    kwargs.setdefault("random_source", _random.Random(0))
    return DirectorWorkloadSessionManager(client, **kwargs)


def test_session_manager_renews_proactively_before_expiry():
    now = 1_800_000_000.0
    expiry = now + 8 * 3600
    client = _FakeSessionClient(expiry, next_expiry=expiry + 8 * 3600)
    manager = _manager(client)
    # Outside the window: no renewal.
    assert manager.ensure_session(now=now) is False
    assert client.renew_calls == 0
    # Inside the renewal window, but before expiry: proactive renewal.
    assert manager.ensure_session(now=expiry - 120) is True
    assert client.renew_calls == 1
    assert manager.status()["last_outcome"] == "renewed"


def test_session_manager_schedule_is_before_expiry_and_jittered():
    now = 1_800_000_000.0
    expiry = now + 8 * 3600
    manager_a = _manager(_FakeSessionClient(expiry), renewal_window_seconds=1800, random_source=_random.Random(1))
    manager_b = _manager(_FakeSessionClient(expiry), renewal_window_seconds=1800, random_source=_random.Random(2))
    manager_a.ensure_session(now=now)
    manager_b.ensure_session(now=now)
    assert expiry - 1800 <= manager_a._renew_at < expiry
    assert expiry - 1800 <= manager_b._renew_at < expiry
    assert manager_a._renew_at != manager_b._renew_at


def test_session_manager_does_not_renew_without_known_expiry():
    client = _FakeSessionClient(None)
    manager = _manager(client)
    assert manager.ensure_session(now=1_800_000_000.0) is False
    assert client.renew_calls == 0
    assert manager.status()["last_outcome"] == "no_session_expiry_known"


def test_session_manager_recovers_an_already_expired_session():
    now = 1_800_000_000.0
    client = _FakeSessionClient(now - 5, next_expiry=now + 8 * 3600)
    manager = _manager(client)
    assert manager.ensure_session(now=now) is True
    assert client.renew_calls == 1


def test_session_manager_serializes_concurrent_renewals():
    now = 1_800_000_000.0
    expiry = now - 1
    client = _FakeSessionClient(expiry, next_expiry=now + 8 * 3600, renew_delay=0.05)
    manager = _manager(client)
    results = []
    barrier = _threading.Barrier(8)

    def worker():
        barrier.wait()
        results.append(manager.ensure_session(now=now))

    threads = [_threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert client.renew_calls == 1
    assert results.count(True) == 1


def test_session_manager_backs_off_after_transient_failure_without_tight_loop():
    now = 1_800_000_000.0
    expiry = now - 1
    client = _FakeSessionClient(
        expiry, fail=DirectorWorkloadDispatchError(
            "director_workload_endpoint_unavailable:/director/workload/session-renewal:URLError"
        )
    )
    manager = _manager(client, min_backoff_seconds=30, max_backoff_seconds=900)
    assert manager.ensure_session(now=now) is False
    assert client.renew_calls == 1
    status = manager.status()
    assert status["consecutive_failures"] == 1
    assert status["last_outcome"].startswith("renewal_failed:")
    # A second call before the backoff elapses must not retry.
    assert manager.ensure_session(now=now + 1) is False
    assert client.renew_calls == 1
    # After the backoff, exactly one more attempt; the delay grows.
    retry_at = manager._next_attempt_at
    assert manager.ensure_session(now=retry_at + 1) is False
    assert client.renew_calls == 2
    assert manager._next_attempt_at > retry_at


def test_session_manager_revoked_identity_or_key_fails_closed_with_backoff():
    now = 1_800_000_000.0
    client = _FakeSessionClient(
        now - 1,
        fail=DirectorWorkloadDispatchError(
            "director_workload_http_rejected:/director/workload/session-renewal:403:director_session_renewal_rejected"
        ),
    )
    manager = _manager(client)
    assert manager.ensure_session(now=now) is False
    status = manager.status()
    assert status["last_outcome"] == "renewal_failed:director_session_renewal_rejected"
    assert status["consecutive_failures"] == 1
    assert status["next_attempt_at"] is not None


def test_session_manager_shutdown_stops_background_thread():
    now = 1_800_000_000.0
    client = _FakeSessionClient(now + 8 * 3600)
    manager = _manager(client)
    manager.clock = lambda: now
    manager.start()
    try:
        assert manager.status()["running"] is True
    finally:
        manager.stop(timeout=2)
    assert manager.status()["running"] is False
    assert client.renew_calls == 0


def test_session_manager_run_exits_on_preexisting_stop_event():
    manager = _manager(_FakeSessionClient(1_800_000_000.0 + 60))
    stop = _threading.Event()
    stop.set()
    manager.run(stop_event=stop)
    assert manager.client.renew_calls == 0


def test_session_manager_status_exposes_only_safe_fields():
    now = 1_800_000_000.0
    manager = _manager(_FakeSessionClient(now + 3600))
    status = manager.status()
    assert set(status) == {
        "session_expires_at", "renew_at", "renewal_window_seconds",
        "consecutive_failures", "next_attempt_at", "last_renewed_at",
        "last_outcome", "running",
    }
    serialized = json.dumps(status)
    assert "access_token" not in serialized
    assert "possession_proof" not in serialized
    assert "private" not in serialized.lower()


def test_get_session_manager_reuses_standard_client_across_dispatches(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_PROACTIVE_RENEWAL_ENABLED", "false")
    stop_director_workload_session_managers()
    created = []

    class StandardClient(_FakeSessionClient):
        def __init__(self):
            super().__init__(1_800_000_000.0 + 8 * 3600)
            self.origin = "https://kdo.example"
            self.workspace_id = "workspace-a"
            self.agent_id = "director-a"
            self.public_jwk = {"kty": "OKP", "crv": "Ed25519", "x": "A" * 43}

    class Factory:
        @classmethod
        def from_environment(cls, *, workspace_id):
            assert workspace_id == "workspace-a"
            client = StandardClient()
            created.append(client)
            return client

    monkeypatch.setattr(
        "services.director_workload_identity_client.DirectorWorkloadClient", Factory
    )
    try:
        first = get_director_workload_session_manager(workspace_id="workspace-a")
        second = get_director_workload_session_manager(workspace_id="workspace-a")
        assert first is second
        assert first.client is second.client
        assert len(created) == 1
    finally:
        stop_director_workload_session_managers()



def test_session_manager_starts_by_default_and_shutdown_hook_stops_it(monkeypatch):
    from pathlib import Path

    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_PROACTIVE_RENEWAL_ENABLED", "true")
    stop_director_workload_session_managers()

    class StandardClient(_FakeSessionClient):
        def __init__(self):
            super().__init__(_time.time() + 8 * 3600)
            self.origin = "https://kdo.example"
            self.workspace_id = "workspace-a"
            self.agent_id = "director-a"
            self.public_jwk = {"kty": "OKP", "crv": "Ed25519", "x": "A" * 43}

    class Factory:
        @classmethod
        def from_environment(cls, *, workspace_id):
            assert workspace_id == "workspace-a"
            return StandardClient()

    monkeypatch.setattr(
        "services.director_workload_identity_client.DirectorWorkloadClient", Factory
    )
    try:
        manager = get_director_workload_session_manager(workspace_id="workspace-a")
        assert manager.status()["running"] is True
        stop_director_workload_session_managers(timeout=2)
        assert manager.status()["running"] is False
    finally:
        stop_director_workload_session_managers()

    # The real dispatch caller obtains the manager lazily (which starts it)
    # and drives an immediate due-session check before dispatch.
    processor = (
        Path(__file__).resolve().parents[1]
        / "services" / "director" / "scheduled_mission_processor.py"
    ).read_text(encoding="utf-8")
    assert "get_director_workload_session_manager(workspace_id=workspace_id)" in processor
    assert "await asyncio.to_thread(manager.ensure_session)" in processor

    # Application lifespan shutdown must stop the process-level managers.
    main = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
    lifespan = main[main.index("async def lifespan("):main.index("def create_app()")]
    assert "from services.director_workload_identity_client import (" in lifespan
    assert "stop_director_workload_session_managers, timeout=5.0" in lifespan


def test_client_observes_session_expiry_from_token_and_renewal_responses():
    from datetime import datetime, timedelta, timezone

    observed = []
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
        session_observer=observed.append,
    )
    now = datetime.now(timezone.utc)
    token_expiry = (now + timedelta(hours=1)).isoformat()
    renewal_expiry = (now + timedelta(hours=8)).isoformat()

    def fake_post(path, body, *, authorization=None, proof=None):
        if path == "/director/workload/nonce":
            return {
                "nonce": "n",
                "token_endpoint_uri": "https://kdo.example/director/workload/token",
                "purpose": "issuance",
            }
        if path == "/director/workload/token":
            return {
                "access_token": "signed.jwt.token",
                "token_type": "DPoP",
                "expires_in": 300,
                "scope": ["director:read", "director:swarm"],
                "session_expires_at": token_expiry,
            }
        if path == "/director/workload/session-renewal-nonce":
            return _renewal_challenge()
        if path == "/director/workload/session-renewal":
            receipt = _renewal_receipt()
            receipt["expires_at"] = renewal_expiry
            return receipt
        raise AssertionError(path)

    client._post = fake_post
    client._access_token()
    expected_token = datetime.fromisoformat(token_expiry).timestamp()
    assert client.session_expires_at == expected_token
    assert observed == [expected_token]
    client.renew_session()
    expected_renewal = datetime.fromisoformat(renewal_expiry).timestamp()
    assert client.session_expires_at == expected_renewal
    assert observed[-1] == expected_renewal


def test_client_records_only_sanitized_renewal_receipt_fields():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    assert client.last_renewal_receipt is None

    def fake_post(path, body, *, authorization=None, proof=None):
        if path == "/director/workload/session-renewal-nonce":
            return _renewal_challenge()
        if path == "/director/workload/session-renewal":
            return _renewal_receipt(session_reused=True)
        raise AssertionError(path)

    client._post = fake_post
    client.renew_session()
    receipt = client.last_renewal_receipt
    assert set(receipt) == {
        "session_id",
        "expires_at",
        "environment",
        "session_reused",
        "renewal_source",
    }
    assert receipt["session_id"] == "wds-new"
    assert receipt["session_reused"] is True
    assert receipt["renewal_source"] == "director_workload_self_renewal"
    assert receipt["expires_at"] == client.session_expires_at


def test_peek_session_manager_never_creates_or_starts_a_manager():
    from services.director_workload_identity_client import (
        peek_director_workload_session_manager,
        stop_director_workload_session_managers,
    )

    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    stop_director_workload_session_managers()
    try:
        assert (
            peek_director_workload_session_manager(
                workspace_id="workspace-a", client=client
            )
            is None
        )
        manager = get_director_workload_session_manager(
            workspace_id="workspace-a", client=client, start=False
        )
        assert (
            peek_director_workload_session_manager(
                workspace_id="workspace-a", client=client
            )
            is manager
        )
        # A different workspace never reuses another workspace's manager.
        assert (
            peek_director_workload_session_manager(
                workspace_id="workspace-b", client=client
            )
            is None
        )
        assert manager.status()["running"] is False
    finally:
        stop_director_workload_session_managers()


def test_session_manager_advancing_expiry_schedules_far_future_wakeup():
    now = 1_800_000_000.0
    expiry = now + 120
    client = _FakeSessionClient(expiry, next_expiry=now + 8 * 3600)
    manager = _manager(client)
    assert manager.ensure_session(now=now) is False
    assert manager.ensure_session(now=expiry) is True
    # A renewed session must move the renewal schedule with the new expiry;
    # the thread only wakes at the bounded idle poll interval.
    assert manager._renew_at is not None
    assert manager._renew_at > expiry + 6 * 3600
    assert manager.next_wakeup_delay(now=expiry + 1) == manager.max_sleep_seconds


def test_session_manager_next_wakeup_does_not_busy_loop_during_min_interval():
    now = 1_800_000_000.0
    client = _FakeSessionClient(now - 1, next_expiry=now + 60)
    manager = _manager(client, min_renewal_interval_seconds=60)
    # Already expired -> renews once at `now`, producing a short new session.
    assert manager.ensure_session(now=now) is True
    # The new schedule may be inside the minimum interval; the next wakeup must
    # wait for the interval instead of polling every second.
    delay = manager.next_wakeup_delay(now=now + 1)
    assert delay >= 30


def test_director_workload_dispatch_reassesses_findings_and_spawns_a_follow_up_wave():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    calls = []
    assessments = [
        {
            "spawned_agents": ["agent-research", "agent-writer"],
            "agents": {
                "agent-research": {"task_id": "task-a", "status": "spawned"},
                "agent-writer": {"task_id": "task-b", "status": "spawned"},
            },
        },
    ]

    def fake_authorized_post(path, body):
        calls.append((path, dict(body)))
        if path.endswith("/swarm/assess"):
            return assessments.pop(0)
        if path.endswith("/advisory/finalize"):
            return {"status": "partial", "phase": "review"}
        return {"status": "completed", "results": [{"agent_id": body["agent_ids"][0], "status": "completed"}]}

    client._authorized_post = fake_authorized_post
    result = client.dispatch_mission(
        mission_id="mission-dynamic",
        task_ids=["task-a", "task-b"],
        correlation_id="correlation-dynamic",
        request_id="request-dynamic",
        task_dependencies={
            "task-a": [],
            "task-b": ["task-a"],
        },
        candidate_assignments=[{
            "agent_id": "agent-research",
            "task_id": "task-a",
            "engine_id": "content_intelligence",
            "capability": "research.analyze",
            "role": "Researcher",
            "priority": 10,
            "estimated_tokens": 500,
        }],
        complexity_score=0.5,
    )

    assess_calls = [
        body for path, body in calls if path.endswith("/swarm/assess")
    ]
    wave_calls = [
        body for path, body in calls if path.endswith("/worker-wave")
    ]
    assert len(assess_calls) == 1
    assert [body["agent_ids"] for body in wave_calls] == [
        ["agent-research"],
        ["agent-writer"],
    ]
    assert result["follow_up_rounds"] == 0
    assert result["stop_reason"] == "all_canonical_tasks_completed"
    assert result["status"] == "dispatched"
    assert result["canonical_task_state_changed"] is False
    assert result["external_actions_permitted"] is False
    assert result["mission_finalization"]["status"] == "partial"
    assert any(path.endswith("/advisory/finalize") for path, _ in calls)


def test_director_workload_dispatch_never_replays_an_uncertain_agent():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    calls = []
    assessment_count = 0

    def fake_authorized_post(path, body):
        nonlocal assessment_count
        calls.append((path, dict(body)))
        if path.endswith("/swarm/assess"):
            assessment_count += 1
            return {
                "spawned_agents": ["agent-uncertain"],
                "agents": {
                    "agent-uncertain": {
                        "task_id": "task-a",
                        "status": "outcome_unknown" if assessment_count > 1 else "spawned",
                    },
                },
            }
        return {"status": "outcome_unknown", "results": []}

    client._authorized_post = fake_authorized_post
    result = client.dispatch_mission(
        mission_id="mission-uncertain",
        task_ids=["task-a"],
        correlation_id="correlation-uncertain",
        request_id="request-uncertain",
        task_dependencies={"task-a": []},
        candidate_assignments=[{
            "agent_id": "agent-uncertain",
            "task_id": "task-a",
            "engine_id": "content_intelligence",
            "capability": "research.analyze",
            "role": "Researcher",
            "priority": 10,
            "estimated_tokens": 500,
        }],
        complexity_score=0.4,
    )

    wave_calls = [body for path, body in calls if path.endswith("/worker-wave")]
    assert len(wave_calls) == 1
    assert wave_calls[0]["agent_ids"] == ["agent-uncertain"]
    assert assessment_count == 1
    assert result["stop_reason"] == "uncertain_worker_wave_requires_reconciliation"
    assert not any(path.endswith("/advisory/finalize") for path, _ in calls)

 
 
def test_director_workload_dispatch_preflights_all_tasks_before_any_wave():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    wave_calls = []

    def fake_authorized_post(path, body):
        if path.endswith("/swarm/assess"):
            return {
                "spawned_agents": ["agent-task-a"],
                "agents": {
                    "agent-task-a": {"task_id": "task-a", "status": "spawned"},
                },
            }
        if path.endswith("/worker-wave"):
            wave_calls.append(body)
            return {"status": "completed"}
        raise AssertionError(path)

    client._authorized_post = fake_authorized_post
    result = client.dispatch_mission(
        mission_id="mission-a",
        task_ids=["task-a", "task-b"],
        correlation_id="correlation-a",
        request_id="request-a",
        task_dependencies={"task-a": [], "task-b": ["task-a"]},
        candidate_assignments=[{
            "agent_id": "agent-task-a",
            "task_id": "task-a",
            "engine_id": "knowledge_base",
            "capability": "knowledge.retrieve_brand_material",
            "role": "Knowledge retriever",
            "priority": 10,
            "estimated_tokens": 500,
        }],
        complexity_score=0.4,
    )
    assert result["status"] == "blocked_no_active_specialist"
    assert result["blocked_task_ids"] == ["task-b"]
    assert result["worker_waves"] == []
    assert wave_calls == []
    assert result["canonical_task_state_changed"] is False

def test_publish_handoff_requests_only_the_separate_director_publish_scope(monkeypatch):
    client = DirectorWorkloadClient(
        origin="https://kdo.example", workspace_id="workspace-a",
        agent_id="director-agent-a", private_key_b64=_seed_b64(),
    )
    captured = {}
    scopes = ("director:read", "director:dispatch", "director:swarm", "director:publish_handoff")

    def fake_post(path, body):
        if path.endswith("/workload/nonce"):
            return {"token_endpoint_uri": "https://kdo.example/director/workload/token",
                "nonce": "nonce-a", "purpose": "issuance"}
        captured.update(body)
        return {"token_type": "DPoP", "access_token": "scoped-token", "expires_in": 600,
            "scope": list(scopes), "session_expires_at": None}

    monkeypatch.setattr(client, "_post", fake_post)
    monkeypatch.setattr(client, "_proof", lambda **kwargs: "signed-proof")
    token = client._issue_token(
        {"workspace_id": "workspace-a", "agent_id": "director-agent-a", "public_jwk": client.public_jwk},
        requested_scopes=scopes,
    )
    assert token == "scoped-token"
    assert captured["requested_scopes"] == sorted(scopes)
    assert client._scoped_tokens[tuple(sorted(scopes))][0] == "scoped-token"


def test_publish_handoff_fails_closed_when_dedicated_scope_is_not_granted(monkeypatch):
    client = DirectorWorkloadClient(
        origin="https://kdo.example", workspace_id="workspace-a",
        agent_id="director-agent-a", private_key_b64=_seed_b64(),
    )
    captured = {}

    def reject(path, body, *, requested_scopes=None):
        captured["path"] = path
        captured["scopes"] = requested_scopes
        raise DirectorWorkloadDispatchError("director_workload_http_rejected:403:workload_scope_not_granted")

    monkeypatch.setattr(client, "_authorized_post", reject)
    result = client.handoff_publish(mission_id="mission-a", correlation_id="correlation-a")
    assert result["status"] == "held"
    assert result["external_actions_permitted"] is False
    assert captured["path"].endswith("/missions/mission-a/orchestration/publish/handoff")
    assert "director:publish_handoff" in captured["scopes"]


def test_dispatch_mission_calls_publish_handoff_only_after_advisory_finalization(monkeypatch):
    client = DirectorWorkloadClient(
        origin="https://kdo.example", workspace_id="workspace-a",
        agent_id="director-agent-a", private_key_b64=_seed_b64(),
    )
    order = []

    def fake_authorized_post(path, body):
        if path.endswith("/swarm/assess"):
            order.append("assess")
            return {"spawned_agents": ["agent-a"], "agents": {"agent-a": {"task_id": "task-a", "status": "spawned"}}}
        if path.endswith("/worker-wave"):
            order.append("worker-wave")
            return {
                "status": "completed",
                "results": [{
                    "agent_id": body["agent_ids"][0],
                    "status": "completed",
                }],
            }
        if path.endswith("/advisory/finalize"):
            order.append("finalize")
            return {"status": "partial", "authority": "none"}
        raise AssertionError(path)

    def fake_handoff(*, mission_id, correlation_id):
        order.append("publish-handoff")
        return {"status": "queued_for_publication", "mission_id": mission_id}

    monkeypatch.setattr(client, "_authorized_post", fake_authorized_post)
    monkeypatch.setattr(client, "handoff_publish", fake_handoff)
    result = client.dispatch_mission(
        mission_id="mission-a", task_ids=["task-a"], correlation_id="corr-a",
        request_id="request-a", task_dependencies={"task-a": []},
        candidate_assignments=[{"agent_id": "agent-a", "task_id": "task-a",
            "engine_id": "content_drafting", "capability": "content.draft_text",
            "role": "Drafter", "priority": 1, "estimated_tokens": 100}],
        publish_handoff=True,
    )
    # The worker-wave receipt already identifies the completed agent and
    # task, so no redundant follow-up assessment is needed before finalizing.
    assert order == ["assess", "worker-wave", "finalize", "publish-handoff"]
    assert result["publish_handoff"]["status"] == "queued_for_publication"
    assert result["external_actions_permitted"] is False

def test_dispatch_holds_when_advisory_finalization_reports_active_agents(monkeypatch):
    client = DirectorWorkloadClient(
        origin="https://kdo.example", workspace_id="workspace-a",
        agent_id="director-agent-a", private_key_b64=_seed_b64(),
    )
    calls = []

    def fake_authorized_post(path, body):
        calls.append(path)
        if path.endswith("/swarm/assess"):
            return {
                "spawned_agents": ["agent-a"],
                "agents": {"agent-a": {"task_id": "task-a", "status": "spawned"}},
            }
        if path.endswith("/worker-wave"):
            return {
                "status": "completed",
                "results": [{"agent_id": "agent-a", "status": "completed"}],
            }
        if path.endswith("/advisory/finalize"):
            raise DirectorWorkloadDispatchError(
                "director_workload_http_rejected:/director/missions/{mission_id}/orchestration/advisory/finalize:409:advisory_mission_has_active_agents"
            )
        raise AssertionError(path)

    def forbidden_handoff(*, mission_id, correlation_id):
        raise AssertionError("publish handoff must remain blocked")

    monkeypatch.setattr(client, "_authorized_post", fake_authorized_post)
    monkeypatch.setattr(client, "handoff_publish", forbidden_handoff)
    result = client.dispatch_mission(
        mission_id="mission-a", task_ids=["task-a"], correlation_id="corr-a",
        request_id="request-a", task_dependencies={"task-a": []},
        candidate_assignments=[{"agent_id": "agent-a", "task_id": "task-a",
            "engine_id": "content_drafting", "capability": "content.draft_text",
            "role": "Drafter", "priority": 1, "estimated_tokens": 100}],
        publish_handoff=True,
    )
    assert result["status"] == "blocked_active_agents"
    assert result["stop_reason"] == "active_agents_pending_completion"
    assert result["mission_finalization"] is None
    assert result["publish_handoff"]["status"] == "blocked"
    assert result["publish_handoff"]["reason"] == "mission_finalization_blocked_active_agents"
    assert not any(path.endswith("/publish/handoff") for path in calls)


def test_director_workload_client_renews_with_separately_granted_publish_scope():
    client = DirectorWorkloadClient(
        origin="https://kdo.example", workspace_id="workspace-a",
        agent_id="director-agent-a", private_key_b64=_seed_b64(),
    )
    client._scoped_tokens[("director:publish_handoff",)] = ("stale-token", 1)

    def fake_post(path, body, *, authorization=None, proof=None):
        if path == "/director/workload/session-renewal-nonce":
            return _renewal_challenge()
        if path == "/director/workload/session-renewal":
            receipt = _renewal_receipt()
            receipt["granted_scopes"] = [
                "director:read", "director:dispatch", "director:swarm", "director:publish_handoff"
            ]
            return receipt
        raise AssertionError(path)

    client._post = fake_post
    client.renew_session()
    assert client.last_renewal_receipt["session_id"] == "wds-new"
    assert client._scoped_tokens == {}



# ── Startup supervisor and independent session bootstrap ─────────────────────

from services.director_workload_identity_client import (
    start_director_workload_session_supervisor,
)


def test_start_supervisor_registers_and_starts_manager(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "true")
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_PROACTIVE_RENEWAL_ENABLED", "true")
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_AGENT_ID", "director-a")
    monkeypatch.setenv("KDO_DIRECTOR_AGENT_PROOF_KEY_B64", _seed_b64())
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_PUBLIC_ORIGIN", "https://kdo.example")
    stop_director_workload_session_managers()

    class StandardClient(_FakeSessionClient):
        def __init__(self):
            super().__init__(_time.time() + 8 * 3600)
            self.origin = "https://kdo.example"
            self.workspace_id = "workspace-a"
            self.agent_id = "director-a"
            self.public_jwk = {"kty": "OKP", "crv": "Ed25519", "x": "A" * 43}

        def bootstrap_session_expiry(self):
            return self.session_expires_at

    class Factory:
        @classmethod
        def from_environment(cls, *, workspace_id):
            assert workspace_id == "workspace-a"
            return StandardClient()

    monkeypatch.setattr(
        "services.director_workload_identity_client.DirectorWorkloadClient", Factory
    )
    try:
        manager = start_director_workload_session_supervisor(
            service_mode="full", default_workspace_id="workspace-a"
        )
        assert manager is not None
        assert manager.status()["running"] is True
        assert get_director_workload_session_manager(
            workspace_id="workspace-a", start=False
        ) is manager
    finally:
        stop_director_workload_session_managers(timeout=2)


def test_start_supervisor_fails_closed_without_required_config(monkeypatch, caplog):
    for name in (
        "DEFAULT_WORKSPACE_ID",
        "KDO_DIRECTOR_WORKLOAD_AGENT_ID",
        "KDO_DIRECTOR_AGENT_PROOF_KEY_B64",
        "KDO_DIRECTOR_WORKLOAD_PUBLIC_ORIGIN",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "true")
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_PROACTIVE_RENEWAL_ENABLED", "true")
    stop_director_workload_session_managers()

    with caplog.at_level(logging.WARNING, logger="kanyoza.director.workload_session"):
        assert start_director_workload_session_supervisor(
            service_mode="full", default_workspace_id=""
        ) is None

    assert "director_workload_session_supervisor_skipped" in caplog.text
    assert "reason=configuration_missing" in caplog.text
    assert "KDO_DIRECTOR_AGENT_PROOF_KEY_B64" in caplog.text
    assert "director_workload_session_supervisor_started" not in caplog.text


def test_start_supervisor_skips_when_mode_or_dispatch_not_enabled(monkeypatch, caplog):
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "true")
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_PROACTIVE_RENEWAL_ENABLED", "true")
    stop_director_workload_session_managers()

    with caplog.at_level(logging.INFO, logger="kanyoza.director.workload_session"):
        assert start_director_workload_session_supervisor(
            service_mode="workers", default_workspace_id="workspace-a"
        ) is None
    assert "reason=service_mode_not_director" in caplog.text

    caplog.clear()
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "false")
    with caplog.at_level(logging.INFO, logger="kanyoza.director.workload_session"):
        assert start_director_workload_session_supervisor(
            service_mode="full", default_workspace_id="workspace-a"
        ) is None
    assert "reason=dispatch_not_enabled" in caplog.text


def test_start_supervisor_fails_closed_on_invalid_identity(monkeypatch, caplog):
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "true")
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_PROACTIVE_RENEWAL_ENABLED", "true")
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_AGENT_ID", "director-a")
    monkeypatch.setenv("KDO_DIRECTOR_AGENT_PROOF_KEY_B64", _seed_b64())
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_PUBLIC_ORIGIN", "http://kdo.example")
    stop_director_workload_session_managers()

    with caplog.at_level(logging.WARNING, logger="kanyoza.director.workload_session"):
        assert start_director_workload_session_supervisor(
            service_mode="full", default_workspace_id="workspace-a"
        ) is None

    assert "director_workload_session_supervisor_failed" in caplog.text
    assert "director_workload_https_origin_required" in caplog.text


class _BootstrapClient(_FakeSessionClient):
    def __init__(self, bootstrap_expiry):
        super().__init__(None)
        self.bootstrap_expiry = bootstrap_expiry
        self.bootstrap_calls = 0

    def bootstrap_session_expiry(self):
        self.bootstrap_calls += 1
        self.session_expires_at = self.bootstrap_expiry
        return self.session_expires_at


class _FailingBootstrapClient(_FakeSessionClient):
    def __init__(self, fail):
        super().__init__(None)
        self.fail = fail
        self.bootstrap_calls = 0

    def bootstrap_session_expiry(self):
        self.bootstrap_calls += 1
        raise self.fail


def test_session_manager_bootstraps_unknown_expiry_without_renewal():
    now = 1_800_000_000.0
    client = _BootstrapClient(now + 8 * 3600)
    manager = _manager(client)

    assert manager.ensure_session(now=now) is False
    assert client.bootstrap_calls == 1
    assert client.renew_calls == 0
    assert manager.status()["last_outcome"] == "bootstrapped"
    assert manager.session_expires_at == now + 8 * 3600

    # Once the expiry is known and not due, the loop neither re-bootstraps nor renews.
    assert manager.ensure_session(now=now + 1) is False
    assert client.bootstrap_calls == 1
    assert client.renew_calls == 0


def test_session_manager_bootstrap_failure_backs_off_without_tight_loop():
    now = 1_800_000_000.0
    client = _FailingBootstrapClient(
        DirectorWorkloadDispatchError(
            "director_workload_http_rejected:/director/workload/nonce:"
            "503:workload_nonce_service_unavailable"
        )
    )
    manager = _manager(client, min_backoff_seconds=30, max_backoff_seconds=900)

    assert manager.ensure_session(now=now) is False
    assert client.bootstrap_calls == 1
    status = manager.status()
    assert status["last_outcome"] == "bootstrap_failed:workload_nonce_service_unavailable"
    assert status["consecutive_failures"] == 1

    delay = manager.next_wakeup_delay(now=now)
    assert 30 <= delay <= 36

    # Before the backoff gate elapses, no second attempt.
    assert manager.ensure_session(now=now + 1) is False
    assert client.bootstrap_calls == 1

    retry_at = manager._next_attempt_at
    assert manager.ensure_session(now=retry_at + 1) is False
    assert client.bootstrap_calls == 2


def test_client_bootstrap_hydrates_expiry_via_token_route_only():
    from datetime import datetime, timedelta, timezone

    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    calls = []
    expiry = (datetime.now(timezone.utc) + timedelta(hours=8)).isoformat()

    def fake_post(path, body, *, authorization=None, proof=None):
        calls.append(path)
        if path == "/director/workload/nonce":
            return {
                "nonce": "n",
                "token_endpoint_uri": "https://kdo.example/director/workload/token",
                "purpose": "issuance",
            }
        if path == "/director/workload/token":
            return {
                "access_token": "signed.jwt.token",
                "token_type": "DPoP",
                "expires_in": 300,
                "scope": ["director:read", "director:swarm"],
                "session_expires_at": expiry,
            }
        raise AssertionError(path)

    client._post = fake_post
    result = client.bootstrap_session_expiry()

    assert calls == ["/director/workload/nonce", "/director/workload/token"]
    assert not any(
        "mission" in path or "swarm/assess" in path or "session-renewal" in path
        for path in calls
    )
    assert result == datetime.fromisoformat(expiry).timestamp()
    assert client.session_expires_at == result


def test_client_bootstrap_recovers_expired_session_with_sanitized_event(caplog):
    from datetime import datetime, timedelta, timezone

    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    calls = []
    attempts = {"token": 0}
    expiry = (datetime.now(timezone.utc) + timedelta(hours=8)).isoformat()

    def fake_post(path, body, *, authorization=None, proof=None):
        calls.append(path)
        if path == "/director/workload/nonce":
            return {
                "nonce": "n",
                "token_endpoint_uri": "https://kdo.example/director/workload/token",
                "purpose": "issuance",
            }
        if path == "/director/workload/token":
            attempts["token"] += 1
            if attempts["token"] == 1:
                raise DirectorWorkloadDispatchError(
                    "director_workload_http_rejected:/director/workload/token:"
                    "403:no_active_registered_workload_grant"
                )
            return {
                "access_token": "signed.jwt.token",
                "token_type": "DPoP",
                "expires_in": 300,
                "scope": ["director:read", "director:swarm"],
                "session_expires_at": expiry,
            }
        if path == "/director/workload/session-renewal-nonce":
            return _renewal_challenge()
        if path == "/director/workload/session-renewal":
            return _renewal_receipt()
        raise AssertionError(path)

    client._post = fake_post
    with caplog.at_level(logging.INFO, logger="kanyoza.director.workload_session"):
        assert client.bootstrap_session_expiry() is not None

    assert calls.count("/director/workload/session-renewal") == 1
    assert not any("mission" in path for path in calls)
    assert "director_workload_session_renewed" in caplog.text
    assert "trigger=expired_session_fallback" in caplog.text
    # The renewal receipt's session id and any token must never be logged.
    assert "wds-new" not in caplog.text
    assert "signed.jwt.token" not in caplog.text


def test_manager_renewal_events_are_sanitized(caplog):
    now = 1_800_000_000.0
    ok_manager = _manager(
        _FakeSessionClient(now - 1, next_expiry=now + 8 * 3600)
    )
    with caplog.at_level(logging.INFO, logger="kanyoza.director.workload_session"):
        assert ok_manager.ensure_session(now=now) is True
    assert "director_workload_session_renewed" in caplog.text
    assert "trigger=proactive" in caplog.text

    caplog.clear()
    fail_manager = _manager(
        _FakeSessionClient(
            now - 1,
            fail=DirectorWorkloadDispatchError(
                "director_workload_http_rejected:/director/workload/session-renewal:"
                "403:director_session_renewal_rejected"
            ),
        )
    )
    with caplog.at_level(logging.WARNING, logger="kanyoza.director.workload_session"):
        assert fail_manager.ensure_session(now=now) is False
    assert "director_workload_session_renewal_failed" in caplog.text
    assert "trigger=proactive" in caplog.text
    assert "director_session_renewal_rejected" in caplog.text
    assert "possession_proof" not in caplog.text
    assert "private" not in caplog.text.lower()


def test_lifespan_starts_supervisor_before_serving_and_stops_managers():
    from pathlib import Path

    main = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
    lifespan = main[main.index("async def lifespan("):main.index("def create_app()")]
    assert "start_director_workload_session_supervisor(" in lifespan
    assert lifespan.index("start_director_workload_session_supervisor(") < lifespan.index("yield")
    assert "stop_director_workload_session_managers, timeout=5.0" in lifespan



@pytest.mark.parametrize(
    ("detail", "safe_code"),
    [
        ("Workload token lacks the required Director scope", "workload_token_scope_missing"),
        (
            "Workload token has been revoked or narrowed by current registry policy",
            "workload_grant_narrowed",
        ),
        ("DPoP proof is required", "dpop_proof_required"),
        ("Workload authorization failed closed", "workload_authorization_failed_closed"),
        ("Workload token lacks a supported resource scope", "workload_resource_scope_missing"),
    ],
)
def test_director_workload_client_maps_additional_auth_rejections_to_safe_codes(
    monkeypatch, detail, safe_code
):
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )

    def reject(request, timeout):
        body = json.dumps({"detail": detail}).encode("utf-8")
        raise HTTPError(request.full_url, 403, "Forbidden", {}, io.BytesIO(body))

    monkeypatch.setattr(
        "services.director_workload_identity_client.urlopen", reject
    )
    with pytest.raises(DirectorWorkloadDispatchError) as caught:
        client._post(
            "/director/missions/mission-a/orchestration/publish/handoff", {}
        )
    assert str(caught.value).endswith(":" + safe_code)
    assert detail not in str(caught.value)
    assert "mission-a" not in str(caught.value)


def test_director_publish_handoff_warning_includes_sanitized_rejection_detail(caplog):
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )

    def reject(path, body, *, requested_scopes):
        raise DirectorWorkloadDispatchError(
            "director_workload_http_rejected:"
            "/director/missions/{mission_id}/orchestration/publish/handoff:"
            "403:workload_token_scope_missing"
        )

    client._authorized_post = reject
    with caplog.at_level(logging.WARNING):
        result = client.handoff_publish(
            mission_id="mission-a", correlation_id="correlation-a"
        )

    assert result["status"] == "held"
    assert result["reason"] == "workload_token_scope_missing"
    assert "detail=director_workload_http_rejected:/director/missions/{mission_id}/orchestration/publish/handoff:403:workload_token_scope_missing" in caplog.text
    assert "mission-a" not in caplog.text
    assert "abc123" not in caplog.text
    assert "signed.jwt" not in caplog.text


def test_verification_headers_use_exact_scope_and_origin_bound_dpop():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    calls = []
    client._access_token_for_scopes = lambda scopes: calls.append(("token", tuple(scopes))) or "short.jwt"
    client._resource_nonce = lambda token: calls.append(("nonce", token)) or "one-time-nonce"
    client._proof = lambda **kwargs: calls.append(("proof", kwargs)) or "signed-proof"

    headers = client.verification_headers(
        method="POST",
        url="https://kdo.example/internal/verification/workspaces/workspace-a/missions/m-1/tasks/t-1",
        workspace_id="workspace-a",
        scope="verification:request",
    )

    assert headers == {
        "Authorization": "Bearer short.jwt",
        "DPoP": "signed-proof",
    }
    assert calls[0] == ("token", ("verification:request",))
    assert calls[1] == ("nonce", "short.jwt")
    assert calls[2][1]["method"] == "POST"
    assert calls[2][1]["uri"] == (
        "https://kdo.example/internal/verification/workspaces/workspace-a/missions/m-1/tasks/t-1"
    )
    assert calls[2][1]["nonce"] == "one-time-nonce"
    assert calls[2][1]["access_token"] == "short.jwt"


@pytest.mark.parametrize(
    "method,url,workspace,scope",
    [
        ("POST", "http://kdo.example/internal/verification/a", "workspace-a", "verification:request"),
        ("POST", "https://attacker.example/internal/verification/a", "workspace-a", "verification:request"),
        ("POST", "https://kdo.example/director/missions/a", "workspace-a", "verification:request"),
        ("GET", "https://kdo.example/internal/verification/a?token=x", "workspace-a", "verification:read"),
        ("POST", "https://kdo.example/internal/verification/a", "workspace-b", "verification:request"),
        ("GET", "https://kdo.example/internal/verification/a", "workspace-a", "verification:request"),
        ("POST", "https://kdo.example/internal/verification/a", "workspace-a", "director:publish_handoff"),
    ],
)
def test_verification_headers_reject_wrong_scope_workspace_or_target(method, url, workspace, scope):
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    with pytest.raises(DirectorWorkloadDispatchError):
        client.verification_headers(
            method=method, url=url, workspace_id=workspace, scope=scope
        )


def test_verification_resource_nonce_expiry_renews_session_then_rebinds_proof():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    token_calls = []
    nonce_calls = []
    renewals = []
    proof_calls = []

    def token(scopes):
        token_calls.append(tuple(scopes))
        return "token-" + str(len(token_calls))

    def nonce(token_value):
        nonce_calls.append(token_value)
        if len(nonce_calls) == 1:
            raise DirectorWorkloadDispatchError(
                "director_workload_http_rejected:/director/workload/resource-nonce:"
                "403:no_active_registered_workload_grant"
            )
        return "fresh-resource-nonce"

    client._access_token_for_scopes = token
    client._resource_nonce = nonce
    client._renew_session_for_fallback = lambda *, trigger: renewals.append(trigger)
    client._proof = lambda **kwargs: proof_calls.append(kwargs) or "fresh-proof"

    headers = client.verification_headers(
        method="GET",
        url="https://kdo.example/internal/verification/workspaces/workspace-a/missions/m-1/tasks/t-1/v-1",
        workspace_id="workspace-a",
        scope="verification:read",
    )

    assert token_calls == [("verification:read",), ("verification:read",)]
    assert nonce_calls == ["token-1", "token-2"]
    assert renewals == ["verification_resource_nonce_expired"]
    assert proof_calls[0]["method"] == "GET"
    assert proof_calls[0]["access_token"] == "token-2"
    assert proof_calls[0]["nonce"] == "fresh-resource-nonce"
    assert headers == {
        "Authorization": "Bearer token-2",
        "DPoP": "fresh-proof",
    }


def test_scoped_token_guard_preserves_existing_publish_handoff_scope_set():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    calls = []
    client._issue_token = lambda identity, requested_scopes=None: (
        calls.append(tuple(requested_scopes)) or "publish-scoped-token"
    )

    token = client._access_token_for_scopes(
        ("director:read", "director:dispatch", "director:swarm", "director:publish_handoff")
    )

    assert token == "publish-scoped-token"
    assert calls == [
        ("director:dispatch", "director:publish_handoff", "director:read", "director:swarm")
    ]


def test_session_expiry_bootstrap_uses_read_only_scope_without_swarm_authority():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    calls = []

    def read_token(scopes):
        calls.append(tuple(scopes))
        client.session_expires_at = 1_900_000_000
        return "read-only-token"

    client._access_token_for_scopes = read_token

    assert client.bootstrap_session_expiry() == 1_900_000_000
    assert calls == [("director:read",)]


def test_resource_nonce_expiry_detail_maps_to_the_bounded_session_renewal_code(monkeypatch):
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )

    def reject(request, timeout):
        body = b'{"detail":"Workload token no longer matches active registry grants"}'
        raise HTTPError(request.full_url, 403, "Forbidden", {}, io.BytesIO(body))

    monkeypatch.setattr(
        "services.director_workload_identity_client.urlopen", reject
    )
    with pytest.raises(
        DirectorWorkloadDispatchError,
        match="no_active_registered_workload_grant",
    ):
        client._resource_nonce("expired-token")



def test_director_workload_dispatch_recovers_persisted_spawned_agent_omitted_from_new_list():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    calls = []

    def fake_authorized_post(path, body):
        calls.append((path, body))
        if path.endswith("/swarm/assess"):
            return {
                # The API only lists newly spawned IDs, but the durable agent
                # snapshot also contains the dependent specialist.
                "spawned_agents": ["agent-kb"],
                "agents": {
                    "agent-kb": {"task_id": "task-kb", "status": "spawned"},
                    "agent-draft": {"task_id": "task-draft", "status": "spawned"},
                },
            }
        if path.endswith("/worker-wave"):
            agent_id = body["agent_ids"][0]
            return {
                "status": "completed",
                "results": [{"agent_id": agent_id, "status": "completed"}],
            }
        if path.endswith("/advisory/finalize"):
            return {
                "status": "partial",
                "publishing_authority_granted": False,
                "external_actions_permitted": False,
            }
        raise AssertionError(path)

    client._authorized_post = fake_authorized_post
    result = client.dispatch_mission(
        mission_id="mission-a",
        task_ids=["task-kb", "task-draft"],
        correlation_id="correlation-a",
        request_id="request-a",
        task_dependencies={"task-kb": [], "task-draft": ["task-kb"]},
        candidate_assignments=None,
    )

    wave_calls = [body for path, body in calls if path.endswith("/worker-wave")]
    assert [body["agent_ids"] for body in wave_calls] == [
        ["agent-kb"],
        ["agent-draft"],
    ]
    assert result["follow_up_rounds"] == 0
    assert result["status"] == "dispatched"
    assert result["stop_reason"] == "all_canonical_tasks_completed"



def test_director_workload_dispatch_retries_only_still_spawned_dependent_agent():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    calls = []
    draft_attempts = 0
    assessments = [
        {
            "spawned_agents": ["agent-kb", "agent-draft"],
            "agents": {
                "agent-kb": {"task_id": "task-kb", "status": "spawned"},
                "agent-draft": {"task_id": "task-draft", "status": "spawned"},
            },
        },
        {
            "spawned_agents": [],
            "agents": {
                "agent-kb": {
                    "task_id": "task-kb",
                    "status": "completed",
                    "contribution": {"status": "completed"},
                },
                "agent-draft": {"task_id": "task-draft", "status": "spawned"},
            },
        },
    ]

    def fake_authorized_post(path, body):
        nonlocal draft_attempts
        calls.append((path, body))
        if path.endswith("/swarm/assess"):
            return assessments.pop(0)
        if path.endswith("/worker-wave"):
            agent_id = body["agent_ids"][0]
            if agent_id == "agent-draft":
                draft_attempts += 1
                if draft_attempts == 1:
                    # The dependency is not ready yet; no agent claim occurs.
                    return {"status": "blocked", "results": []}
            return {
                "status": "completed",
                "results": [{"agent_id": agent_id, "status": "completed"}],
            }
        if path.endswith("/advisory/finalize"):
            return {
                "status": "partial",
                "publishing_authority_granted": False,
                "external_actions_permitted": False,
            }
        raise AssertionError(path)

    client._authorized_post = fake_authorized_post
    result = client.dispatch_mission(
        mission_id="mission-a",
        task_ids=["task-kb", "task-draft"],
        correlation_id="correlation-a",
        request_id="request-a",
        task_dependencies={"task-kb": [], "task-draft": ["task-kb"]},
        candidate_assignments=None,
    )

    wave_calls = [body for path, body in calls if path.endswith("/worker-wave")]
    assert [body["agent_ids"] for body in wave_calls] == [
        ["agent-kb"],
        ["agent-draft"],
        ["agent-draft"],
    ]
    assert wave_calls[1]["idempotency_prefix"] != wave_calls[2]["idempotency_prefix"]
    assert result["follow_up_rounds"] == 1
    assert result["status"] == "dispatched"
    assert result["stop_reason"] == "all_canonical_tasks_completed"


def test_director_workload_retry_uses_fresh_agent_after_failed_wave():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    calls = []
    assessment_count = 0

    def fake_authorized_post(path, body):
        nonlocal assessment_count
        if path.endswith("/swarm/assess"):
            calls.append(("assessment", dict(body)))
            assessment_count += 1
            if assessment_count == 1:
                return {
                    "spawned_agents": ["agent-kb", "agent-draft"],
                    "agents": {
                        "agent-kb": {
                            "task_id": "task-kb",
                            "status": "completed",
                            "contribution": {"status": "completed"},
                        },
                        "agent-draft": {
                            "task_id": "task-draft",
                            "status": "failed",
                        },
                    },
                }
            return {
                "spawned_agents": ["agent-draft-retry"],
                "agents": {
                    "agent-kb": {
                        "task_id": "task-kb",
                        "status": "completed",
                        "contribution": {"status": "completed"},
                    },
                    "agent-draft": {
                        "task_id": "task-draft",
                        "status": "failed",
                    },
                    "agent-draft-retry": {
                        "task_id": "task-draft",
                        "status": "spawned",
                    },
                },
            }
        if path.endswith("/worker-wave"):
            calls.append(("worker-wave", dict(body)))
            return {
                "status": "completed",
                "results": [{
                    "agent_id": body["agent_ids"][0],
                    "status": "completed",
                }],
            }
        if path.endswith("/advisory/finalize"):
            return {"status": "partial", "phase": "review"}
        raise AssertionError(path)

    client._authorized_post = fake_authorized_post
    result = client.dispatch_mission(
        mission_id="mission-a",
        task_ids=["task-kb", "task-draft"],
        correlation_id="correlation-a",
        request_id="request-a",
        task_dependencies={"task-kb": [], "task-draft": []},
        candidate_assignments=[
            {
                "agent_id": "agent-kb",
                "task_id": "task-kb",
                "engine_id": "knowledge_base",
                "capability": "knowledge.retrieve_brand_material",
                "role": "Knowledge retriever",
                "priority": 10,
                "estimated_tokens": 500,
            },
            {
                "agent_id": "agent-draft",
                "task_id": "task-draft",
                "engine_id": "content_drafting",
                "capability": "content.draft_text",
                "role": "Drafter",
                "priority": 8,
                "estimated_tokens": 800,
            },
        ],
        complexity_score=0.4,
    )

    assessment_calls = [body for kind, body in calls if kind == "assessment"]
    wave_calls = [body for kind, body in calls if kind == "worker-wave"]
    assert len(assessment_calls) == 2
    assert assessment_calls[1]["idempotency_prefix"].endswith("_f1")
    assert [body["agent_ids"] for body in wave_calls] == [["agent-draft-retry"]]
    assert result["follow_up_rounds"] == 1
    assert result["status"] == "dispatched"


def test_director_workload_retry_keeps_tasks_blocked_when_follow_up_has_no_roster():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )
    assessment_count = 0
    calls = []

    def fake_authorized_post(path, body):
        nonlocal assessment_count
        if path.endswith("/swarm/assess"):
            assessment_count += 1
            calls.append(("assessment", dict(body)))
            if assessment_count == 1:
                return {
                    "spawned_agents": ["agent-kb", "agent-draft"],
                    "agents": {
                        "agent-kb": {
                            "task_id": "task-kb",
                            "status": "completed",
                            "contribution": {"status": "completed"},
                        },
                        "agent-draft": {
                            "task_id": "task-draft",
                            "status": "failed",
                        },
                    },
                }
            return {
                "spawned_agents": [],
                "agents": {
                    "agent-kb": {
                        "task_id": "task-kb",
                        "status": "completed",
                        "contribution": {"status": "completed"},
                    },
                    "agent-draft": {
                        "task_id": "task-draft",
                        "status": "failed",
                    },
                },
            }
        if path.endswith("/worker-wave"):
            raise AssertionError("terminal agent identities must not be replayed")
        if path.endswith("/advisory/finalize"):
            return {"status": "partial", "phase": "review"}
        raise AssertionError(path)

    client._authorized_post = fake_authorized_post
    result = client.dispatch_mission(
        mission_id="mission-a",
        task_ids=["task-kb", "task-draft"],
        correlation_id="correlation-a",
        request_id="request-a",
        task_dependencies={"task-kb": [], "task-draft": []},
        candidate_assignments=[
            {
                "agent_id": "agent-kb",
                "task_id": "task-kb",
                "engine_id": "knowledge_base",
                "capability": "knowledge.retrieve_brand_material",
                "role": "Knowledge retriever",
                "priority": 10,
                "estimated_tokens": 500,
            },
            {
                "agent_id": "agent-draft",
                "task_id": "task-draft",
                "engine_id": "content_drafting",
                "capability": "content.draft_text",
                "role": "Drafter",
                "priority": 8,
                "estimated_tokens": 800,
            },
        ],
        complexity_score=0.4,
    )

    assert assessment_count == 3
    assert result["follow_up_rounds"] == 2
    assert result["status"] == "blocked_no_active_specialist"
    assert result["blocked_task_ids"] == ["task-draft"]
    assert result["blocked_reason"] == "no_additional_specialists_recommended"
