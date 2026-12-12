from __future__ import annotations

import base64
import json
import io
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
                    "agent-draft": {"task_id": "task-draft"},
                    "agent-research": {"task_id": "task-research"},
                },
            }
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



def test_director_workload_dispatch_rejects_empty_assessment_instead_of_success():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )

    def fake_authorized_post(path, body):
        if path.endswith("/swarm/assess"):
            return {"spawned_agents": [], "agents": {}}
        raise AssertionError("worker-wave must not run without spawned specialists")

    client._authorized_post = fake_authorized_post
    with pytest.raises(
        DirectorWorkloadDispatchError,
        match="spawned_no_specialists",
    ):
        client.dispatch_mission(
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
        wave_prefixes.append(body["idempotency_prefix"])
        return {"status": "completed"}

    client._authorized_post = fake_authorized_post
    args = {
        "mission_id": "mission-a",
        "task_ids": ["task-a"],
        "correlation_id": "correlation-a",
        "request_id": "request-a",
        "task_dependencies": {"task-a": []},
        "candidate_assignments": [],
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
        return {"status": "completed"}

    client._authorized_post = fake_authorized_post
    result = client.dispatch_mission(
        mission_id="mission-a",
        task_ids=["task-a", "task-b"],
        correlation_id="correlation-a",
        request_id="request-a",
        task_dependencies={"task-a": [], "task-b": ["task-a"]},
        candidate_assignments=[],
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
    with pytest.raises(
        DirectorWorkloadDispatchError,
        match="task_without_active_specialist",
    ):
        client.dispatch_mission(
            mission_id="mission-a",
            task_ids=["task-a", "task-b"],
            correlation_id="correlation-a",
            request_id="request-a",
            task_dependencies={"task-a": [], "task-b": ["task-a"]},
            candidate_assignments=[],
            complexity_score=0.4,
        )


def test_director_workload_dispatch_acknowledges_all_completed_mission_tasks():
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=_seed_b64(),
    )

    def fake_authorized_post(path, body):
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
        candidate_assignments=[],
        complexity_score=0.4,
    )

    assert result["status"] == "already_completed"
    assert result["worker_waves"] == []
