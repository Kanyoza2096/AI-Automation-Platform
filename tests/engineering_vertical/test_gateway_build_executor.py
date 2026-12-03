import subprocess
from types import SimpleNamespace

import pytest

from services.kdo_engineering_gateway_agents import (
    GatewayAgentError,
    make_gateway_build_executor,
)


class FakeGateway:
    def __init__(self, patch):
        self.patch = patch
        self.calls = []

    def complete_structured(self, prompt, **kwargs):
        self.calls.append((prompt, kwargs))
        return SimpleNamespace(
            ok=True,
            data={"status": "succeeded", "summary": "Added calculator module",
                  "evidence": {"patch_text": self.patch}},
            request_id="gateway-request-1",
            provider="fake",
            model="fake-model",
        )


def _task():
    return SimpleNamespace(
        task_id="task-1", tenant_id="tenant-1", workspace_id="workspace-1",
        objective="Build a simple Python calculator application",
        acceptance_criteria=("Support four arithmetic operations", "Reject division by zero"),
    )


def _workspace(tmp_path):
    root = tmp_path / "managed"
    workspace = root / "task-1"
    workspace.mkdir(parents=True)
    subprocess.run(["git", "init", str(workspace)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(workspace), "config", "user.email", "test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(workspace), "config", "user.name", "KDO tests"], check=True)
    (workspace / "README.md").write_text("# Existing project\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(workspace), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(workspace), "commit", "-m", "initial"], check=True, capture_output=True)
    return root, workspace


def _patch(path="calculator.py"):
    return (
        f"diff --git a/{path} b/{path}\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        f"+++ b/{path}\n"
        "@@ -0,0 +1,2 @@\n"
        "+def add(a, b):\n"
        "+    return a + b\n"
    )


def _patch_applier(calls):
    def apply(workspace_path, patch_text, *, cancellation_event=None):
        calls.append({
            "workspace": workspace_path,
            "patch": patch_text,
            "cancellation_event": cancellation_event,
        })
        return {
            "status": "passed",
            "exit_code": 0,
            "authoritative": True,
            "container_cleanup": "confirmed",
            "sandbox": "docker_network_none_readonly_rootfs",
        }
    return apply


def test_gateway_builder_applies_patch_only_after_host_authorization(tmp_path):
    root, workspace = _workspace(tmp_path)
    gateway = FakeGateway(_patch())
    events = []
    patch_calls = []
    builder = make_gateway_build_executor(
        gateway=gateway,
        workspace_root=str(root),
        authorize=lambda action, task: events.append(("authorize", action, task)) or True,
        patch_applier=lambda workspace_path, patch_text, **kwargs:
            events.append(("apply", workspace_path, patch_text, kwargs))
            or patch_calls.append(patch_text)
            or {
                "status": "passed", "authoritative": True,
                "container_cleanup": "confirmed",
                "sandbox": "docker_network_none_readonly_rootfs",
            },
    )
    result = builder(str(workspace), _task(), ("Inspect the repository", "Implement calculator"))
    assert result["status"] == "build_patch_applied"
    assert result["tests_run"] is False
    assert result["release_authorized"] is False
    assert result["evidence_authority"] == "isolated_docker_patch_application"
    assert result["patch_application"]["sandbox"] == "docker_network_none_readonly_rootfs"
    assert not (workspace / "calculator.py").exists()  # No host-side mutation.
    assert events[0][0:2] == ("authorize", "build_patch")
    assert events[1][0] == "apply"
    assert patch_calls == [_patch()]
    assert gateway.calls[0][1]["caller"] == "code_intelligence"
    assert "ROLE TEMPLATE (implementer v1)" in gateway.calls[0][0]
    assert "Implement only the assigned objective" in gateway.calls[0][0]


def test_gateway_builder_denied_authorization_does_not_mutate_workspace(tmp_path):
    root, workspace = _workspace(tmp_path)
    patch_calls = []
    builder = make_gateway_build_executor(
        gateway=FakeGateway(_patch()), workspace_root=str(root),
        authorize=lambda *_: False,
        patch_applier=lambda *args, **kwargs: patch_calls.append(args) or {
            "status": "passed", "authoritative": True, "container_cleanup": "confirmed"
        },
    )
    with pytest.raises(GatewayAgentError, match="not_authorized"):
        builder(str(workspace), _task(), ("Implement calculator",))
    assert not (workspace / "calculator.py").exists()
    assert patch_calls == []


def test_gateway_builder_rejects_traversal_patch_before_authorization(tmp_path):
    root, workspace = _workspace(tmp_path)
    called = []
    patch_calls = []
    builder = make_gateway_build_executor(
        gateway=FakeGateway(_patch("../outside.py")), workspace_root=str(root),
        authorize=lambda *_: called.append(True) or True,
        patch_applier=lambda *args, **kwargs: patch_calls.append(args) or {
            "status": "passed", "authoritative": True, "container_cleanup": "confirmed"
        },
    )
    with pytest.raises(GatewayAgentError, match="patch_path_not_allowed"):
        builder(str(workspace), _task(), ("Implement calculator",))
    assert called == []
    assert patch_calls == []
    assert not (tmp_path / "outside.py").exists()


def test_gateway_builder_rejects_workspace_outside_managed_root(tmp_path):
    root, workspace = _workspace(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    builder = make_gateway_build_executor(
        gateway=FakeGateway(_patch()), workspace_root=str(root),
        authorize=lambda *_: True,
        patch_applier=lambda *_a, **_k: {"status": "passed", "authoritative": True, "container_cleanup": "confirmed"},
    )
    with pytest.raises(GatewayAgentError, match="workspace_outside_managed_root"):
        builder(str(outside), _task(), ("Implement calculator",))


@pytest.mark.parametrize("unsafe_path", [
    "deployment/staging.env",
    ".github/workflows/ship.yml",
    "infra/main.tf",
    "docker-compose.yml",
])
def test_gateway_builder_rejects_deployment_and_infrastructure_paths(tmp_path, unsafe_path):
    root, workspace = _workspace(tmp_path)
    authorized = []
    builder = make_gateway_build_executor(
        gateway=FakeGateway(_patch(unsafe_path)), workspace_root=str(root),
        authorize=lambda *_: authorized.append(True) or True,
        patch_applier=lambda *_a, **_k: {"status": "passed", "authoritative": True, "container_cleanup": "confirmed"},
    )
    with pytest.raises(GatewayAgentError, match="patch_path_not_allowed"):
        builder(str(workspace), _task(), ("Implement calculator",))
    assert authorized == []



def test_gateway_builder_marks_patch_transport_uncertainty_for_worker_reconciliation(tmp_path):
    root, workspace = _workspace(tmp_path)
    builder = make_gateway_build_executor(
        gateway=FakeGateway(_patch()),
        workspace_root=str(root),
        authorize=lambda *_: True,
        patch_applier=lambda *_args, **_kwargs: {
            "status": "outcome_unknown",
            "authoritative": False,
            "workspace_mutation": "unknown",
            "container_cleanup": "confirmed",
        },
    )
    with pytest.raises(GatewayAgentError, match="outcome_unknown"):
        builder(str(workspace), _task(), ("Implement calculator",))
    assert not (workspace / "calculator.py").exists()


def test_gateway_builder_requires_explicit_isolated_patch_applier(tmp_path):
    root, workspace = _workspace(tmp_path)
    with pytest.raises(TypeError):
        make_gateway_build_executor(
            gateway=FakeGateway(_patch()),
            workspace_root=str(root),
            authorize=lambda *_: True,
        )
