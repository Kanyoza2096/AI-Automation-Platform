import hashlib
import threading

from services.kdo_engineering_remote_test_runner import make_remote_test_runner_factory


class _Provider:
    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.requests = []

    def run_tests(self, request):
        self.requests.append(request)
        if self.error:
            raise self.error
        return self.result(request)


def test_remote_runner_bridge_packages_workspace_and_returns_advisory_result(tmp_path):
    root = tmp_path / "managed"
    task = root / "tenant-a" / "task-a"
    task.mkdir(parents=True)
    (task / "test_sample.py").write_text("def test_ok(): assert True\n", encoding="utf-8")
    (task / ".env").write_text("SECRET=excluded", encoding="utf-8")
    provider = _Provider(result=lambda request: {
        "status": "passed", "exit_code": 0, "stdout": "1 passed", "stderr": "",
        "workspace_sha256": request.workspace_sha256,
        "execution_id": "exec-1", "cleanup_confirmed": True,
    })
    factory = make_remote_test_runner_factory(
        provider=provider, workspace_root=root, test_profile="pytest", timeout_seconds=30,
    )
    runner = factory(str(task), object(), (), cancellation_event=threading.Event())
    result = runner(0)
    assert result["status"] == "passed"
    assert result["authoritative"] is False
    assert result["workspace_sha256"] == hashlib.sha256(provider.requests[0].workspace_archive).hexdigest()
    assert b"SECRET=excluded" not in provider.requests[0].workspace_archive


def test_remote_runner_bridge_fails_closed_when_provider_throws(tmp_path):
    root = tmp_path / "managed"
    task = root / "tenant-a" / "task-a"
    task.mkdir(parents=True)
    (task / "test_sample.py").write_text("assert True\n", encoding="utf-8")
    provider = _Provider(error=RuntimeError("provider failure"))
    factory = make_remote_test_runner_factory(
        provider=provider, workspace_root=root, test_profile="pytest",
    )
    result = factory(str(task), object(), ())(0)
    assert result["status"] == "unknown"
    assert result["authoritative"] is False
    assert result["cleanup_confirmed"] is False
    assert result["execution_id"] is None


def test_remote_runner_bridge_does_not_dispatch_after_cancellation(tmp_path):
    root = tmp_path / "managed"
    task = root / "tenant-a" / "task-a"
    task.mkdir(parents=True)
    provider = _Provider(result=lambda request: {})
    cancelled = threading.Event()
    cancelled.set()
    factory = make_remote_test_runner_factory(
        provider=provider, workspace_root=root, test_profile="pytest",
    )
    result = factory(str(task), object(), (), cancellation_event=cancelled)(0)
    assert result["status"] == "cancelled"
    assert provider.requests == []
