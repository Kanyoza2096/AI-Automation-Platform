from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import pytest

from services.director.orchestration.contracts import MissionTaskContext
from services.director.orchestration.system_testing_identity import (
    CanonicalSystemTestingPrincipalFactory,
    SYSTEM_TESTING_AUDIENCE,
    VerifiedSystemTestingServiceIdentity,
)
from services.kdo_system_testing_engine import MUTATE_SCOPE


NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)


def context(**overrides):
    values = {
        "task_id": "task-1",
        "mission_id": "mission-1",
        "workspace_id": "workspace-1",
        "capability": "system.verify.read_only",
        "objective": "Run read-only KDO verification",
        "inputs": {},
        "correlation_id": "corr-1",
        "attempt_id": "attempt-1",
    }
    values.update(overrides)
    return MissionTaskContext(**values)


@dataclass(frozen=True)
class Binding:
    tenant_id: str
    workspace_id: str
    enabled: bool = True


class Resolver:
    def __init__(self, binding):
        self.binding = binding
        self.requested_workspace = None

    def resolve_workspace(self, workspace_id):
        self.requested_workspace = workspace_id
        return self.binding


class Issuer:
    def __init__(self, assertion):
        self.assertion = assertion
        self.kwargs = None

    def issue(self, **kwargs):
        self.kwargs = kwargs
        return self.assertion


def assertion(**overrides):
    values = {
        "authenticated": True,
        "principal_type": "service",
        "audience": SYSTEM_TESTING_AUDIENCE,
        "tenant_id": "tenant-1",
        "workspace_id": "workspace-1",
        "actor_id": "director-system-testing",
        "scopes": frozenset({MUTATE_SCOPE}),
        "expires_at": NOW + timedelta(minutes=2),
    }
    values.update(overrides)
    return VerifiedSystemTestingServiceIdentity(**values)


MISSING = object()


def factory(binding=MISSING, identity=None):
    resolver = Resolver(Binding("tenant-1", "workspace-1") if binding is MISSING else binding)
    issuer = Issuer(identity or assertion())
    return CanonicalSystemTestingPrincipalFactory(
        workspace_tenant_resolver=resolver,
        service_identity_issuer=issuer,
        now=lambda: NOW,
    ), resolver, issuer


def test_factory_resolves_canonical_tenant_and_requests_only_queue_scope():
    subject, resolver, issuer = factory()

    import asyncio
    principal = asyncio.run(subject(context()))

    assert resolver.requested_workspace == "workspace-1"
    assert issuer.kwargs == {
        "tenant_id": "tenant-1",
        "workspace_id": "workspace-1",
        "audience": SYSTEM_TESTING_AUDIENCE,
        "required_scopes": frozenset({MUTATE_SCOPE}),
    }
    assert principal.tenant_id == "tenant-1"
    assert principal.workspace_id == "workspace-1"
    assert principal.actor_id == "director-system-testing"
    assert principal.role == "operator"
    assert principal.scopes == (MUTATE_SCOPE,)


@pytest.mark.parametrize(
    "binding",
    [
        None,
        Binding("", "workspace-1"),
        Binding("tenant-1", "workspace-other"),
        Binding("tenant-1", "workspace-1", enabled=False),
    ],
)
def test_factory_rejects_missing_or_invalid_canonical_binding(binding):
    subject, _, issuer = factory(binding=binding)

    import asyncio
    with pytest.raises(ValueError):
        asyncio.run(subject(context()))

    assert issuer.kwargs is None


@pytest.mark.parametrize(
    "identity",
    [
        assertion(authenticated=False),
        assertion(principal_type="user"),
        assertion(audience="another-service"),
        assertion(tenant_id="tenant-other"),
        assertion(workspace_id="workspace-other"),
        assertion(actor_id=""),
        assertion(actor_id=None),
        assertion(scopes=None),
        assertion(scopes=frozenset({MUTATE_SCOPE, "kdo.testing.certify"})),
        assertion(scopes=frozenset()),
        assertion(expires_at=NOW),
        assertion(expires_at=datetime(2026, 12, 16, 12, 1)),
    ],
)
def test_factory_rejects_untrusted_or_overprivileged_identity(identity):
    subject, _, _ = factory(identity=identity)

    import asyncio
    with pytest.raises(ValueError):
        asyncio.run(subject(context()))


def test_factory_rejects_platform_scope_before_identity_issuance():
    subject, _, issuer = factory()

    import asyncio
    with pytest.raises(ValueError, match="workspace_scope_required"):
        asyncio.run(subject(context(scope_type="platform", workspace_id=None)))

    assert issuer.kwargs is None


def test_factory_rejects_naive_or_invalid_clock():
    resolver = Resolver(Binding("tenant-1", "workspace-1"))
    issuer = Issuer(assertion())
    subject = CanonicalSystemTestingPrincipalFactory(
        workspace_tenant_resolver=resolver,
        service_identity_issuer=issuer,
        now=lambda: datetime(2026, 12, 16, 12, 0),
    )

    import asyncio
    with pytest.raises(ValueError, match="clock_invalid"):
        asyncio.run(subject(context()))
