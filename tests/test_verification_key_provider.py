import base64

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from services.verification.key_provider import (
    EnvironmentVerificationSigningKeyProvider,
    VerificationSigningKeyUnavailable,
)


def valid_env():
    seed = bytes(range(32))
    return {
        "KDO_VERIFICATION_VERIFIER_ID": "kdo-native-verifier",
        "KDO_VERIFICATION_SIGNING_KEY_ID": "kdo-native-verifier",
        "KDO_VERIFICATION_SIGNING_PRIVATE_KEY_B64": base64.b64encode(seed).decode(),
    }


def test_environment_provider_loads_private_key_and_exposes_public_key_only():
    key = EnvironmentVerificationSigningKeyProvider.from_environment(valid_env())

    assert key.verifier_id == "kdo-native-verifier"
    assert key.key_id == "kdo-native-verifier"
    assert len(base64.urlsafe_b64decode(key.public_key_b64url() + "==")) == 32
    assert isinstance(key.private_key, Ed25519PrivateKey)
    assert "private" not in repr(key)


@pytest.mark.parametrize(
    "mutations",
    [
        {"KDO_VERIFICATION_VERIFIER_ID": ""},
        {"KDO_VERIFICATION_SIGNING_KEY_ID": "different-key"},
        {"KDO_VERIFICATION_SIGNING_PRIVATE_KEY_B64": "not-base64!"},
        {"KDO_VERIFICATION_SIGNING_PRIVATE_KEY_B64": base64.b64encode(b"short").decode()},
    ],
)
def test_environment_provider_fails_closed_on_incomplete_or_invalid_key(mutations):
    env = valid_env()
    env.update(mutations)

    with pytest.raises(VerificationSigningKeyUnavailable):
        EnvironmentVerificationSigningKeyProvider.from_environment(env)
