"""WP-15 ecosystem extension contract tests."""
from __future__ import annotations

import pytest

from services.director.extension_contract import (
    EXTENSION_SCHEMA,
    ExtensionContractError,
    ExtensionManifest,
    ExtensionRegistry,
    RuntimeRange,
    extension_fingerprint,
    sign_extension,
    validate_extension,
)


KEY = b"local-test-extension-key"
RUNTIME = "1.4.0"


class FakeActionContract:
    def __init__(self, action_type: str) -> None:
        self.action_type = action_type

    def validate(self, payload):
        return isinstance(payload, dict)


def manifest(**overrides):
    values = {
        "schema": EXTENSION_SCHEMA,
        "extension_id": "acme.analytics",
        "version": "1.0.0",
        "contract_version": 1,
        "capabilities": ("analytics.report",),
        "side_effect_class": "advisory_only",
        "runtime": RuntimeRange("1.0.0", "2.0.0"),
        "signer": "acme",
        "tenant_scope": "tenant-a",
    }
    values.update(overrides)
    return ExtensionManifest(**values)


def signed(**overrides):
    return sign_extension(manifest(**overrides), KEY)


def registry(**overrides):
    contracts = overrides.pop(
        "action_contracts", {"external.publish": FakeActionContract("external.publish")}
    )
    return ExtensionRegistry(
        signing_key=KEY,
        runtime_version=RUNTIME,
        action_contracts=contracts,
    )


def test_signed_extension_registers_without_authority():
    registered = registry().register(signed())

    assert registered.lifecycle == "REGISTERED"
    assert extension_fingerprint(registered).startswith("sha256:")


def test_unsigned_extension_is_rejected():
    with pytest.raises(ExtensionContractError, match="extension_signature_required"):
        validate_extension(
            manifest(), runtime_version=RUNTIME, signing_key=KEY
        )


def test_tampered_extension_signature_is_rejected():
    value = signed()
    tampered = ExtensionManifest(**{**value.__dict__, "capabilities": ("analytics.export",)})

    with pytest.raises(ExtensionContractError, match="extension_signature_invalid"):
        validate_extension(tampered, runtime_version=RUNTIME, signing_key=KEY)


def test_duplicate_capability_is_rejected():
    with pytest.raises(ExtensionContractError, match="duplicate_extension_capability"):
        registry().register(signed(capabilities=("analytics.report", "analytics.report")))


def test_incompatible_runtime_is_rejected():
    with pytest.raises(ExtensionContractError, match="extension_runtime_incompatible"):
        registry().register(signed(runtime=RuntimeRange("2.0.0", "3.0.0")))


@pytest.mark.parametrize("contract_version", [1, 2])
def test_supported_contract_versions_are_accepted(contract_version):
    registered = registry().register(signed(contract_version=contract_version))

    assert registered.contract_version == contract_version


def test_unsupported_contract_version_is_rejected():
    with pytest.raises(
        ExtensionContractError, match="unsupported_extension_contract_version"
    ):
        registry().register(signed(contract_version=3))


def test_external_extension_requires_action_kernel_contract():
    with pytest.raises(
        ExtensionContractError, match="external_extension_requires_action_contract"
    ):
        registry().register(signed(side_effect_class="external_action"))


def test_external_extension_with_unknown_contract_is_rejected():
    with pytest.raises(
        ExtensionContractError, match="action_kernel_contract_not_found"
    ):
        registry().register(
            signed(
                side_effect_class="external_action",
                action_contract_refs=("external.missing",),
            )
        )


def test_advisory_extension_cannot_declare_action_contract():
    with pytest.raises(
        ExtensionContractError, match="advisory_extension_cannot_declare_action_contract"
    ):
        registry().register(signed(action_contract_refs=("external.publish",)))


def test_duplicate_extension_version_is_rejected():
    subject = registry()
    subject.register(signed())

    with pytest.raises(
        ExtensionContractError, match="extension_version_already_registered"
    ):
        subject.register(signed())


def test_admission_requires_registered_active_extension():
    subject = registry()
    denied = subject.admit(
        extension_id="acme.analytics",
        version="1.0.0",
        capability="analytics.report",
        tenant_id="tenant-a",
        workspace_id="ws-a",
    )

    assert denied.allowed is False
    assert denied.reason == "extension_not_registered"
    assert denied.to_dict()["execution_authority_granted"] is False


def test_admission_denies_unknown_capability():
    subject = registry()
    subject.register(signed())

    denied = subject.admit(
        extension_id="acme.analytics",
        version="1.0.0",
        capability="analytics.delete",
        tenant_id="tenant-a",
        workspace_id="ws-a",
    )

    assert denied.allowed is False
    assert denied.reason == "extension_capability_not_declared"


def test_admission_denies_cross_tenant_use():
    subject = registry()
    subject.register(signed())

    denied = subject.admit(
        extension_id="acme.analytics",
        version="1.0.0",
        capability="analytics.report",
        tenant_id="tenant-b",
        workspace_id="ws-b",
    )

    assert denied.allowed is False
    assert denied.reason == "extension_tenant_mismatch"


def test_retired_extension_cannot_be_admitted():
    subject = registry()
    subject.register(signed())
    subject.deprecate("acme.analytics", "1.0.0")
    subject.retire("acme.analytics", "1.0.0")

    denied = subject.admit(
        extension_id="acme.analytics",
        version="1.0.0",
        capability="analytics.report",
        tenant_id="tenant-a",
        workspace_id="ws-a",
    )

    assert denied.allowed is False
    assert denied.reason == "extension_not_active"


def test_external_extension_is_admitted_only_to_action_kernel():
    subject = registry()
    subject.register(
        signed(
            side_effect_class="external_action",
            action_contract_refs=("external.publish",),
        )
    )

    admitted = subject.admit(
        extension_id="acme.analytics",
        version="1.0.0",
        capability="analytics.report",
        tenant_id="tenant-a",
        workspace_id="ws-a",
        action_contract_ref="external.publish",
    )

    assert admitted.allowed is True
    assert admitted.requires_action_kernel is True
    assert admitted.to_dict()["execution_authority_granted"] is False


def test_external_extension_denies_undeclared_action_contract():
    subject = registry()
    subject.register(
        signed(
            side_effect_class="external_action",
            action_contract_refs=("external.publish",),
        )
    )

    denied = subject.admit(
        extension_id="acme.analytics",
        version="1.0.0",
        capability="analytics.report",
        tenant_id="tenant-a",
        workspace_id="ws-a",
        action_contract_ref="external.other",
    )

    assert denied.allowed is False
    assert denied.reason == "extension_action_contract_not_declared"
