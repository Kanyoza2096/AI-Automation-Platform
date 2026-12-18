from fastapi import FastAPI
from fastapi.testclient import TestClient
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import hashlib
import pytest

from services.director.evidence_verification import (
    VerificationAuthority,
    build_verification_record,
    sign_verification_record,
)
from services.verification.api import (
    VerificationCaller,
    create_verification_router,
)


class Authenticator:
    def __init__(self, caller=None, fail=False):
        self.caller = caller
        self.fail = fail

    async def authenticate(self, request):
        if self.fail:
            raise RuntimeError("invalid workload proof")
        return self.caller


class TaskSource:
    async def load_task(self, *, workspace_id, mission_id, task_id):
        from services.verification.engine import VerificationTask
        return VerificationTask(
            workspace_id=workspace_id,
            mission_id=mission_id,
            task_id=task_id,
            producer_id="content-drafter",
            objective="Check task evidence.",
        )


class Engine:
    def __init__(self, signing_key):
        self.calls = []
        self.signing_key = signing_key

    async def verify_task(self, *, task, verification_id):
        self.calls.append((task, verification_id))
        unsigned = build_verification_record(
            verification_id=verification_id,
            workspace_id=task.workspace_id,
            mission_id=task.mission_id,
            task_id=task.task_id,
            verifier_id="kdo-native-verifier",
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
        signed = sign_verification_record(
            unsigned, self.signing_key,
            signer_key_id="kdo-native-verifier",
        )
        self.last_record = signed
        return signed


class Store:
    def __init__(self):
        self.record = None

    def get(self, **scope):
        assert scope == {
            "workspace_id": "ws-1",
            "mission_id": "mission-1",
            "task_id": "task-1",
            "verification_id": "verify-1",
        }
        return self.record


def make_client(caller):
    app = FastAPI()
    app.state.kdo_verification_authenticator = Authenticator(caller=caller)
    app.state.kdo_verification_task_source = TaskSource()
    signing_key = Ed25519PrivateKey.generate()
    app.state.kdo_verification_engine = Engine(signing_key)
    app.state.kdo_verification_authority = VerificationAuthority(
        trusted_verifiers={"kdo-native-verifier": signing_key.public_key()}
    )
    app.state.kdo_verification_record_store = Store()
    app.state.kdo_verification_director_service_id = "kdo-director-service"
    app.include_router(create_verification_router())
    return TestClient(app), app


def test_internal_verification_endpoint_uses_canonical_task_and_scoped_service_identity():
    caller = VerificationCaller(
        service_id="kdo-director-service",
        workspace_id="ws-1",
        scopes=("verification:request", "verification:read"),
    )
    client, app = make_client(caller)

    response = client.post(
        "/internal/verification/workspaces/ws-1/missions/mission-1/tasks/task-1",
        json={"verification_id": "verify-1"},
    )

    assert response.status_code == 201
    assert response.json()["result"] == "UNCERTAIN"
    assert len(app.state.kdo_verification_engine.calls) == 1
    task, _ = app.state.kdo_verification_engine.calls[0]
    assert task.producer_id == "content-drafter"
    assert app.state.kdo_verification_authority.verify_signature(
        app.state.kdo_verification_engine.last_record
    )


@pytest.mark.parametrize(
    "caller",
    [
        VerificationCaller(
            service_id="other-service", workspace_id="ws-1",
            scopes=("verification:request",),
        ),
        VerificationCaller(
            service_id="kdo-director-service", workspace_id="ws-other",
            scopes=("verification:request",),
        ),
        VerificationCaller(
            service_id="kdo-director-service", workspace_id="ws-1",
            scopes=("director:read",),
        ),
    ],
)
def test_internal_verification_endpoint_rejects_wrong_service_scope_or_workspace(caller):
    client, _ = make_client(caller)
    response = client.post(
        "/internal/verification/workspaces/ws-1/missions/mission-1/tasks/task-1",
        json={"verification_id": "verify-1"},
    )
    assert response.status_code == 403


def test_internal_verification_endpoint_fails_closed_without_service_composition():
    app = FastAPI()
    app.include_router(create_verification_router())
    response = TestClient(app).post(
        "/internal/verification/workspaces/ws-1/missions/mission-1/tasks/task-1",
        json={"verification_id": "verify-1"},
    )
    assert response.status_code == 503


def test_internal_verification_endpoint_rejects_extra_caller_supplied_task_fields():
    caller = VerificationCaller(
        service_id="kdo-director-service",
        workspace_id="ws-1",
        scopes=("verification:request",),
    )
    client, _ = make_client(caller)
    response = client.post(
        "/internal/verification/workspaces/ws-1/missions/mission-1/tasks/task-1",
        json={"verification_id": "verify-1", "producer_id": "attacker"},
    )
    assert response.status_code == 422


def test_internal_verification_read_revalidates_persisted_signature_and_scope():
    caller = VerificationCaller(
        service_id="kdo-director-service",
        workspace_id="ws-1",
        scopes=("verification:read",),
    )
    client, app = make_client(caller)
    engine = app.state.kdo_verification_engine
    from services.verification.engine import VerificationTask
    record = __import__("asyncio").run(
        engine.verify_task(
            task=VerificationTask(
                workspace_id="ws-1",
                mission_id="mission-1",
                task_id="task-1",
                producer_id="content-drafter",
                objective="Check task evidence.",
            ),
            verification_id="verify-1",
        )
    )
    app.state.kdo_verification_record_store.record = record

    response = client.get(
        "/internal/verification/workspaces/ws-1/missions/mission-1/tasks/task-1/verify-1"
    )

    assert response.status_code == 200
    assert response.json()["signature"] == record.signature


def test_internal_verification_read_rejects_tampered_persisted_record():
    caller = VerificationCaller(
        service_id="kdo-director-service",
        workspace_id="ws-1",
        scopes=("verification:read",),
    )
    client, app = make_client(caller)
    engine = app.state.kdo_verification_engine
    from services.verification.engine import VerificationTask
    record = __import__("asyncio").run(
        engine.verify_task(
            task=VerificationTask(
                workspace_id="ws-1",
                mission_id="mission-1",
                task_id="task-1",
                producer_id="content-drafter",
                objective="Check task evidence.",
            ),
            verification_id="verify-1",
        )
    )
    from dataclasses import replace
    app.state.kdo_verification_record_store.record = replace(
        record, reason="tampered after signing"
    )

    response = client.get(
        "/internal/verification/workspaces/ws-1/missions/mission-1/tasks/task-1/verify-1"
    )

    assert response.status_code == 422


def test_internal_verification_request_is_idempotent_for_persisted_verification_id():
    caller = VerificationCaller(
        service_id="kdo-director-service",
        workspace_id="ws-1",
        scopes=("verification:request",),
    )
    client, app = make_client(caller)
    engine = app.state.kdo_verification_engine
    from services.verification.engine import VerificationTask
    record = __import__("asyncio").run(
        engine.verify_task(
            task=VerificationTask(
                workspace_id="ws-1",
                mission_id="mission-1",
                task_id="task-1",
                producer_id="content-drafter",
                objective="Check task evidence.",
            ),
            verification_id="verify-1",
        )
    )
    app.state.kdo_verification_record_store.record = record
    app.state.kdo_verification_engine.calls.clear()

    response = client.post(
        "/internal/verification/workspaces/ws-1/missions/mission-1/tasks/task-1",
        json={"verification_id": "verify-1"},
    )

    assert response.status_code == 201
    assert response.json() == record.to_dict()
    assert app.state.kdo_verification_engine.calls == []
