from fastapi.testclient import TestClient
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from services.verification.key_provider import VerificationSigningKey
from services.verification.service import create_verification_app


class Adapter:
    pass


def make_key():
    return VerificationSigningKey(
        verifier_id="kdo-native-verifier",
        key_id="kdo-native-verifier",
        private_key=Ed25519PrivateKey.generate(),
    )


def dependencies():
    return {
        "signing_key": make_key(),
        "evidence_source": Adapter(),
        "reviewer": Adapter(),
        "record_store": Adapter(),
        "workload_authenticator": Adapter(),
        "canonical_task_source": Adapter(),
        "expected_director_service_id": "kdo-director-service",
    }


def test_standalone_service_composes_in_separate_app_and_exposes_liveness_only():
    app = create_verification_app(**dependencies())
    client = TestClient(app)

    response = client.get("/health/live")

    assert response.status_code == 200
    assert response.json() == {
        "status": "alive",
        "service": "kdo-verification-engine",
    }
    assert app.state.kdo_verification_engine.verifier_id == "kdo-native-verifier"
    assert app.state.kdo_verification_authority.trusted_verifier_ids == (
        "kdo-native-verifier",
    )
    assert any(
        route.path.startswith("/internal/verification/")
        for route in app.routes
    )
    assert not any(route.path == "/health/ready" for route in app.routes)


@pytest.mark.parametrize(
    "missing",
    [
        "evidence_source",
        "reviewer",
        "record_store",
        "workload_authenticator",
        "canonical_task_source",
    ],
)
def test_standalone_service_rejects_missing_trust_boundary_adapter(missing):
    kwargs = dependencies()
    kwargs[missing] = None

    with pytest.raises(ValueError, match=f"verification_{missing}_required"):
        create_verification_app(**kwargs)


def test_standalone_service_requires_explicit_director_caller_identity():
    kwargs = dependencies()
    kwargs["expected_director_service_id"] = " "

    with pytest.raises(ValueError, match="expected_director_service_id_required"):
        create_verification_app(**kwargs)
