import base64
import json

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from services.director import runtime_agent_proof_key as module


def _decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * ((4 - len(value) % 4) % 4))


def test_runtime_director_key_derives_public_jwk_from_secret(monkeypatch):
    seed = bytes(range(32))
    encoded = base64.urlsafe_b64encode(seed).rstrip(b"=").decode("ascii")
    monkeypatch.setenv("KDO_DIRECTOR_AGENT_PROOF_KEY_B64", encoded)

    private_key, jwk = module.load_runtime_director_proof_key()

    assert set(jwk) == {"kty", "crv", "x"}
    assert jwk["kty"] == "OKP"
    assert jwk["crv"] == "Ed25519"
    assert len(_decode(jwk["x"])) == 32
    assert private_key.public_key().public_bytes_raw() == _decode(jwk["x"])


def test_runtime_director_key_rejects_missing_or_malformed_seed(monkeypatch):
    monkeypatch.delenv("KDO_DIRECTOR_AGENT_PROOF_KEY_B64", raising=False)
    try:
        module.load_runtime_director_proof_key()
        assert False, "missing secret must fail closed"
    except RuntimeError as exc:
        assert "missing_or_invalid" in str(exc)

    monkeypatch.setenv("KDO_DIRECTOR_AGENT_PROOF_KEY_B64", "not-a-key")
    try:
        module.load_runtime_director_proof_key()
        assert False, "malformed secret must fail closed"
    except RuntimeError:
        pass


def test_runtime_possession_proof_is_signed_by_matching_private_key(monkeypatch):
    seed = bytes(range(32))
    encoded = base64.urlsafe_b64encode(seed).rstrip(b"=").decode("ascii")
    monkeypatch.setenv("KDO_DIRECTOR_AGENT_PROOF_KEY_B64", encoded)
    private_key, jwk = module.load_runtime_director_proof_key()

    proof = module.create_runtime_possession_proof(
        private_key, jwk, nonce="single-use-nonce",
        target_uri="https://kdo.example/director/workload/token",
    )
    header_part, claims_part, signature_part = proof.split(".")
    header = json.loads(_decode(header_part))
    claims = json.loads(_decode(claims_part))
    Ed25519PublicKey.from_public_bytes(_decode(jwk["x"])).verify(
        _decode(signature_part), f"{header_part}.{claims_part}".encode("ascii")
    )

    assert header == {"typ": "dpop+jwt", "alg": "EdDSA", "jwk": jwk}
    assert claims["htm"] == "POST"
    assert claims["htu"] == "https://kdo.example/director/workload/token"
    assert claims["nonce"] == "single-use-nonce"
    assert isinstance(claims["iat"], int)
    assert claims["jti"]
