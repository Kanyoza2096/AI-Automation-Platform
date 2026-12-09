"""V67.11 provider certification contract.

Defines the minimum evidence a provider adapter must expose before KDO may use
it for autonomous side-effect recovery. This is a contract, not an executor.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Protocol, runtime_checkable


@runtime_checkable
class ExternalProviderCertificationAdapter(Protocol):
    """Provider adapter surface required for autonomous certification."""

    provider_name: str
    sandbox: bool

    def submit(self, *, idempotency_key: str, correlation_id: str, **kwargs: Any) -> dict[str, Any]: ...

    def reconcile(self, *, idempotency_key: str, correlation_id: str) -> dict[str, Any]: ...

    def isolation_evidence(self) -> dict[str, Any]: ...

    def idempotency_evidence(self) -> dict[str, Any]: ...

    def termination_evidence(self) -> dict[str, Any]: ...


@dataclass(frozen=True)
class CertificationResult:
    status: str
    checks: dict[str, bool]
    evidence: dict[str, Any]
    errors: tuple[str, ...] = ()
    independent: bool = False


def certify_adapter(
    adapter: ExternalProviderCertificationAdapter,
    *,
    verifier_evidence: Mapping[str, Any] | None = None,
) -> CertificationResult:
    """Run structural certification without causing a provider side effect.

    Structural checks are necessary but not independent certification. A
    provider's self-declaration can only yield ``declared_only``. ``passed``
    requires a separate verifier attestation whose identity differs from the
    provider and which cites durable evidence.
    """
    errors: list[str] = []
    checks: dict[str, bool] = {}
    evidence: dict[str, Any] = {}

    checks["protocol"] = isinstance(adapter, ExternalProviderCertificationAdapter)
    if not checks["protocol"]:
        errors.append("adapter does not implement the certification protocol")
        return CertificationResult("blocked", checks, evidence, tuple(errors))

    checks["named_provider"] = bool(str(getattr(adapter, "provider_name", "")).strip())
    checks["sandbox_declared"] = getattr(adapter, "sandbox", False) is True
    if not checks["named_provider"]:
        errors.append("provider_name is required")
    if not checks["sandbox_declared"]:
        errors.append("certification adapters must explicitly declare sandbox=True")

    for name, fn in (
        ("idempotency", adapter.idempotency_evidence),
        ("isolation", adapter.isolation_evidence),
        ("termination", adapter.termination_evidence),
    ):
        try:
            value = fn()
            evidence[name] = value
            checks[f"{name}_evidence"] = isinstance(value, dict) and bool(value)
        except Exception as exc:  # certification is fail-closed
            checks[f"{name}_evidence"] = False
            errors.append(f"{name} evidence failed: {exc}")

    required_idempotency = evidence.get("idempotency", {})
    checks["provider_idempotency_documented"] = required_idempotency.get("atomic") is True and required_idempotency.get("key_scoped") is True
    if not checks["provider_idempotency_documented"]:
        errors.append("provider idempotency must be atomic and key-scoped")

    isolation = evidence.get("isolation", {})
    checks["sandbox_isolation"] = isolation.get("isolated") is True and isolation.get("production_access") is False
    if not checks["sandbox_isolation"]:
        errors.append("sandbox must be isolated and deny production access")

    termination = evidence.get("termination", {})
    checks["controlled_termination"] = termination.get("worker_termination_supported") is True and termination.get("side_effect_after_kill_testable") is True
    if not checks["controlled_termination"]:
        errors.append("controlled worker termination evidence is required")

    checks["reconciliation_surface"] = callable(getattr(adapter, "reconcile", None))
    if not checks["reconciliation_surface"]:
        errors.append("reconciliation surface is required")

    verifier = dict(verifier_evidence or {})
    verifier_id = str(verifier.get("verifier_id") or "").strip()
    provider_id = str(getattr(adapter, "provider_name", "") or "").strip()
    refs = verifier.get("evidence_refs")
    checks["independent_verification"] = bool(
        verifier_id
        and verifier_id != provider_id
        and verifier.get("attested") is True
        and isinstance(refs, (list, tuple))
        and any(str(ref).strip() for ref in refs)
    )
    if not checks["independent_verification"]:
        errors.append("independent verifier attestation with evidence refs is required")
    else:
        evidence["independent_verification"] = verifier

    structural_ok = all(
        value for key, value in checks.items() if key != "independent_verification"
    ) and not [e for e in errors if "independent verifier" not in e]
    independent = checks["independent_verification"]
    if not structural_ok:
        status = "blocked"
    elif independent:
        status = "passed"
    else:
        status = "declared_only"
    return CertificationResult(status, checks, evidence, tuple(errors), independent)
