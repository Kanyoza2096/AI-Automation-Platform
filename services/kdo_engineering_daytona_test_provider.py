"""Concrete Daytona-backed remote test provider for governed KDO worker jobs.

Only the task-scoped test runner is remote. Build/patch generation, job leasing,
Governance/Action Kernel authorization, admission receipts and release decisions
remain inside KDO. Provider evidence is untrusted and advisory.
"""
from __future__ import annotations

import hashlib
import importlib.metadata
import json
import posixpath
import queue
import re
import shlex
import threading
import time
from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import Any, Callable

from services.kdo_engineering_test_execution_provider import EngineeringTestRequest
from services.kdo_engineering_workspace_packager import TaskWorkspacePackager, WorkspaceResultValidator


class DaytonaRemoteTestProviderError(RuntimeError):
    """The remote test provider could not satisfy a required safety contract."""


_ALLOWED_TEST_COMMANDS = {
    "pytest": ["python", "-m", "pytest", "-q"],
    "unittest": ["python", "-m", "unittest", "discover", "-v"],
    "compileall": ["python", "-m", "compileall", "-q", "."],
}
_ARCHIVE_NAME = ".kdo-worker-workspace.tar.gz"
_OUTPUT_LIMIT = 20_000

# The fixed in-sandbox wrapper drains both output streams while retaining only
# their bounded tails. Task-controlled output cannot grow the SDK response
# without limit. The actual command vector comes only from the host allow-list.
_TEST_RUNNER_SCRIPT = r'''
import json
import os
import signal
import subprocess
import threading

print_marker = "KDO_DAYTONA_TEST_RUNNER_V1"
COMMAND = __COMMAND_JSON__
TIMEOUT_SECONDS = __TIMEOUT_SECONDS__
OUTPUT_LIMIT = __OUTPUT_LIMIT__

buffers = {"stdout": bytearray(), "stderr": bytearray()}
lock = threading.Lock()


def drain(name, stream):
    while True:
        chunk = stream.read(8192)
        if not chunk:
            return
        with lock:
            buffers[name].extend(chunk)
            if len(buffers[name]) > OUTPUT_LIMIT:
                del buffers[name][:-OUTPUT_LIMIT]


status = "unknown"
exit_code = None
try:
    process = subprocess.Popen(
        COMMAND,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=os.environ.copy(),
        start_new_session=(os.name == "posix"),
        shell=False,
    )
    readers = [
        threading.Thread(target=drain, args=("stdout", process.stdout), daemon=True),
        threading.Thread(target=drain, args=("stderr", process.stderr), daemon=True),
    ]
    for reader in readers:
        reader.start()
    try:
        exit_code = process.wait(timeout=TIMEOUT_SECONDS)
        status = "completed"
    except subprocess.TimeoutExpired:
        status = "timed_out"
        try:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        except ProcessLookupError:
            pass
        except Exception:
            try:
                process.kill()
            except Exception:
                status = "unknown"
        try:
            process.wait(timeout=5)
        except Exception:
            status = "unknown"
    for reader in readers:
        reader.join(timeout=5)
        if reader.is_alive():
            status = "unknown"
except Exception as error:
    status = "unknown"
    with lock:
        buffers["stderr"].extend(type(error).__name__.encode("utf-8"))

with lock:
    stdout = bytes(buffers["stdout"]).decode("utf-8", errors="replace")
    stderr = bytes(buffers["stderr"]).decode("utf-8", errors="replace")
if status != "completed":
    exit_code = None
print(json.dumps({
    "marker": print_marker,
    "status": status,
    "exit_code": exit_code,
    "stdout": stdout,
    "stderr": stderr,
}, ensure_ascii=False))
'''

# This script is constant host code. No task/model value is interpolated into a
# shell command. The archive is checked again in the sandbox before extraction.
_EXTRACT_SCRIPT = r'''
import hashlib
import json
import os
import tarfile
from pathlib import PurePosixPath

ARCHIVE_PATH = __ARCHIVE_PATH__
WORKSPACE_PATH = __WORKSPACE_PATH__
MANIFEST_NAME = "KDO_WORKSPACE_MANIFEST.json"
MAX_FILES = 2000
MAX_FILE_BYTES = 2_000_000
MAX_TOTAL_BYTES = 10_000_000
EXCLUDED_DIRS = {
    ".git", ".hg", ".svn", ".venv", "venv", "node_modules", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".idea", ".vscode",
    ".aws", ".ssh", ".kube", ".docker", ".azure", ".gcloud", ".terraform",
    ".pulumi", ".vault", ".secrets",
}
EXCLUDED_NAMES = {
    ".env", ".envrc", ".netrc", ".npmrc", ".pypirc", ".git-credentials",
    ".dockercfg", "credentials", "credentials.json", "secrets.json",
    "service-account.json", "azureauth.json", "gcloud.json",
    "terraform.tfstate", "terraform.tfstate.backup", "id_rsa", "id_ed25519",
}
EXCLUDED_SUFFIXES = (
    ".pem", ".key", ".p12", ".pfx", ".keystore", ".tfstate", ".tfstate.backup",
)


def safe_path(value):
    if (not isinstance(value, str) or not value or "\\" in value or ":" in value
            or len(value) > 1024 or value.startswith("/") or value.endswith("/")
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise RuntimeError("workspace_archive_path_invalid")
    path = PurePosixPath(value)
    if (path.is_absolute() or str(path) != value
            or any(part in {"", ".", ".."} or len(part) > 255 for part in path.parts)):
        raise RuntimeError("workspace_archive_path_invalid")
    lowered = tuple(part.lower() for part in path.parts)
    name = lowered[-1]
    if (any(part in EXCLUDED_DIRS for part in lowered)
            or name in EXCLUDED_NAMES
            or name.startswith(".env.")
            or name.endswith(EXCLUDED_SUFFIXES)):
        raise RuntimeError("workspace_archive_credential_path_forbidden")
    return path.as_posix()


if os.path.lexists(WORKSPACE_PATH):
    raise RuntimeError("workspace_destination_already_exists")

files = {}
manifest_bytes = None
total_bytes = 0
with tarfile.open(ARCHIVE_PATH, "r:gz") as archive:
    members = archive.getmembers()
    if len(members) > MAX_FILES + 1:
        raise RuntimeError("workspace_archive_file_count_exceeded")
    for member in members:
        name = safe_path(member.name)
        if not member.isfile() or member.issym() or member.islnk():
            raise RuntimeError("workspace_archive_non_regular_member")
        if member.size < 0:
            raise RuntimeError("workspace_archive_member_size_invalid")
        if name == MANIFEST_NAME:
            if manifest_bytes is not None or member.size > 2_000_000:
                raise RuntimeError("workspace_archive_manifest_invalid")
        else:
            if name in files or len(files) >= MAX_FILES:
                raise RuntimeError("workspace_archive_duplicate_or_excess_file")
            if member.size > MAX_FILE_BYTES or total_bytes + member.size > MAX_TOTAL_BYTES:
                raise RuntimeError("workspace_archive_size_limit_exceeded")
            total_bytes += member.size
        source = archive.extractfile(member)
        if source is None:
            raise RuntimeError("workspace_archive_member_unreadable")
        data = source.read(member.size + 1)
        if len(data) != member.size:
            raise RuntimeError("workspace_archive_member_size_mismatch")
        if name == MANIFEST_NAME:
            manifest_bytes = data
        else:
            files[name] = data

if manifest_bytes is None:
    raise RuntimeError("workspace_archive_manifest_required")
manifest = json.loads(manifest_bytes.decode("utf-8"))
if not isinstance(manifest, dict) or manifest.get("version") != 1 or isinstance(manifest.get("version"), bool):
    raise RuntimeError("workspace_archive_manifest_version_invalid")
entries = manifest.get("files")
if not isinstance(entries, list) or len(entries) != len(files):
    raise RuntimeError("workspace_archive_manifest_file_set_mismatch")

expected = {}
for item in entries:
    if not isinstance(item, dict):
        raise RuntimeError("workspace_archive_manifest_entry_invalid")
    name = safe_path(item.get("path"))
    size = item.get("size")
    digest = item.get("sha256")
    if (name == MANIFEST_NAME or name in expected
            or isinstance(size, bool) or not isinstance(size, int) or size < 0
            or not isinstance(digest, str) or len(digest) != 64
            or any(char not in "0123456789abcdef" for char in digest)):
        raise RuntimeError("workspace_archive_manifest_entry_invalid")
    expected[name] = (size, digest)

actual = {
    name: (len(data), hashlib.sha256(data).hexdigest())
    for name, data in files.items()
}
if expected != actual:
    raise RuntimeError("workspace_archive_manifest_integrity_mismatch")

os.mkdir(WORKSPACE_PATH, 0o700)
root = os.path.realpath(WORKSPACE_PATH)
for name, data in files.items():
    destination = os.path.join(root, *PurePosixPath(name).parts)
    parent = os.path.dirname(destination)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    real_parent = os.path.realpath(parent)
    if os.path.commonpath((root, real_parent)) != root:
        raise RuntimeError("workspace_archive_extraction_escape")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(destination, flags, 0o600)
    with os.fdopen(descriptor, "wb") as target:
        target.write(data)

print("KDO_WORKSPACE_ARCHIVE_VERIFIED", len(files))
'''


def _state_value(value: Any) -> str:
    return str(getattr(value, "value", value) or "").strip().lower().split(".")[-1]


def _not_found_error(error: BaseException) -> bool:
    status = getattr(error, "status_code", None)
    if status is None:
        status = getattr(error, "status", None)
    name = type(error).__name__.lower()
    return status == 404 or "notfound" in name or "not_found" in name


class DaytonaRemoteTestProvider:
    """Daytona implementation of the existing KDO remote test-provider seam.

    The SDK is loaded lazily and its installed distribution version must match
    the exact host-configured version. No Daytona request is made at construction.
    Network egress is blocked at sandbox creation, the runtime image is digest
    pinned, and returned evidence is never authoritative.
    """

    def __init__(
        self,
        *,
        api_key: str,
        image_name: str,
        expected_sdk_version: str,
        cpu_cores: int = 1,
        memory_gib: int = 2,
        disk_gib: int = 5,
        target: str | None = None,
        client_factory: Callable[[], Any] | None = None,
        create_params_factory: Callable[[], Any] | None = None,
        workspace_validator: WorkspaceResultValidator | None = None,
        create_timeout_seconds: int = 180,
        upload_timeout_seconds: int = 60,
        stop_timeout_seconds: int = 45,
        delete_timeout_seconds: int = 45,
        output_limit: int = _OUTPUT_LIMIT,
    ) -> None:
        if not isinstance(api_key, str) or not api_key.strip():
            raise DaytonaRemoteTestProviderError("daytona_api_key_required")
        if not isinstance(image_name, str) or not re.fullmatch(
            r"[^\s]+@sha256:[0-9a-f]{64}", image_name.strip()
        ):
            raise DaytonaRemoteTestProviderError("daytona_worker_image_digest_required")
        if not isinstance(expected_sdk_version, str) or not re.fullmatch(
            r"[0-9]+\.[0-9]+\.[0-9]+(?:[a-zA-Z0-9.+-]*)?", expected_sdk_version.strip()
        ):
            raise DaytonaRemoteTestProviderError("daytona_sdk_exact_version_required")
        for name, value, minimum, maximum in (
            ("cpu_cores", cpu_cores, 1, 4),
            ("memory_gib", memory_gib, 1, 8),
            ("disk_gib", disk_gib, 2, 10),
            ("create_timeout_seconds", create_timeout_seconds, 30, 300),
            ("upload_timeout_seconds", upload_timeout_seconds, 5, 300),
            ("stop_timeout_seconds", stop_timeout_seconds, 5, 120),
            ("delete_timeout_seconds", delete_timeout_seconds, 5, 120),
            ("output_limit", output_limit, 100, 100_000),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
                raise DaytonaRemoteTestProviderError(f"{name}_out_of_range")

        self._api_key = api_key.strip()
        self._image_name = image_name.strip()
        self._expected_sdk_version = expected_sdk_version.strip()
        self._cpu_cores = cpu_cores
        self._memory_gib = memory_gib
        self._disk_gib = disk_gib
        self._target = target.strip() if isinstance(target, str) and target.strip() else None
        self._client_factory = client_factory
        self._create_params_factory = create_params_factory
        self._workspace_validator = workspace_validator or WorkspaceResultValidator()
        self._create_timeout_seconds = create_timeout_seconds
        self._upload_timeout_seconds = upload_timeout_seconds
        self._stop_timeout_seconds = stop_timeout_seconds
        self._delete_timeout_seconds = delete_timeout_seconds
        self._output_limit = output_limit
        self._daytona_client: Any = None

    def validate_runtime_dependency(self) -> None:
        """Fail during trusted host composition if the optional SDK is absent or mismatched."""
        if self._client_factory is not None:
            # An injected client is a test seam; production host composition never injects one.
            return
        try:
            installed_version = importlib.metadata.version("daytona")
        except importlib.metadata.PackageNotFoundError as exc:
            raise DaytonaRemoteTestProviderError("daytona_sdk_not_installed") from exc
        if installed_version != self._expected_sdk_version:
            raise DaytonaRemoteTestProviderError("daytona_sdk_version_mismatch")
        try:
            from daytona import Daytona, DaytonaConfig
            from daytona.v0 import CreateSandboxFromImageParams, Resources
        except ImportError as exc:
            raise DaytonaRemoteTestProviderError("daytona_sdk_import_failed") from exc
        # Resolve the lazy SDK symbols now, before the worker can claim a job.
        _ = (CreateSandboxFromImageParams, Daytona, DaytonaConfig, Resources)

    def probe_connection(self) -> dict[str, Any]:
        """Verify the configured Daytona API credential with a read-only inventory call.

        This deliberately does not create a sandbox. A successful result proves
        the SDK can authenticate and reach the configured Daytona account API;
        actual sandbox lifecycle remains covered by the governed execution and
        acceptance paths.
        """
        client = self._client()
        api = self._v0_api(client)
        list_sandboxes = getattr(api, "list", None)
        if not callable(list_sandboxes):
            raise DaytonaRemoteTestProviderError("daytona_inventory_api_unavailable")
        try:
            # Bound the API round trip so a stalled control plane cannot leave
            # runtime readiness and worker liveness waiting indefinitely.
            inventory = list_sandboxes(request_timeout=8.0)
            iterator = iter(inventory)
            next(iterator, None)
        except Exception as exc:
            raise DaytonaRemoteTestProviderError("daytona_api_probe_failed") from exc
        return {
            "provider": "daytona",
            "status": "ready",
            "sdk_version": self._expected_sdk_version,
            "inventory_api": "responding",
            "sandbox_created": False,
        }

    def _client(self) -> Any:
        if self._daytona_client is not None:
            return self._daytona_client
        if self._client_factory is not None:
            self._daytona_client = self._client_factory()
            return self._daytona_client
        self.validate_runtime_dependency()
        from daytona import Daytona, DaytonaConfig
        config = DaytonaConfig(api_key=self._api_key)
        self._daytona_client = Daytona(config)
        return self._daytona_client

    @staticmethod
    def _v0_api(client: Any) -> Any:
        """Return the explicitly versioned v0 API exposed by Daytona SDK v2."""
        api = getattr(client, "v0", None)
        if api is None:
            raise DaytonaRemoteTestProviderError("daytona_v0_namespace_unavailable")
        return api

    def _create_params(self) -> Any:
        if self._create_params_factory is not None:
            return self._create_params_factory()
        try:
            from daytona.v0 import CreateSandboxFromImageParams, Resources
        except ImportError as exc:
            raise DaytonaRemoteTestProviderError("daytona_sdk_create_params_unavailable") from exc
        return CreateSandboxFromImageParams(
            image=self._image_name,
            language="python",
            resources=Resources(
                cpu=self._cpu_cores,
                memory=self._memory_gib,
                disk=self._disk_gib,
            ),
            public=False,
            network_block_all=True,
            network_allow_list=None,
            domain_allow_list=None,
            auto_stop_interval=10,
            ephemeral=True,
            target=self._target,
        )

    @staticmethod
    def _params_match_safety_contract(params: Any, *, cpu: int, memory: int, disk: int) -> bool:
        def read(name: str) -> Any:
            return params.get(name) if isinstance(params, Mapping) else getattr(params, name, None)

        resources = read("resources")
        def resource(name: str) -> Any:
            return resources.get(name) if isinstance(resources, Mapping) else getattr(resources, name, None)

        return (
            read("public") is False
            and read("network_block_all") is True
            and read("network_allow_list") is None
            and read("domain_allow_list") is None
            and read("ephemeral") is True
            and resource("cpu") == cpu
            and resource("memory") == memory
            and resource("disk") == disk
        )

    def _sandbox_matches_safety_contract(self, sandbox: Any) -> bool:
        return (
            getattr(sandbox, "public", None) is False
            and getattr(sandbox, "network_block_all", None) is True
            and getattr(sandbox, "network_allow_list", None) is None
            and getattr(sandbox, "domain_allow_list", None) is None
            and getattr(sandbox, "cpu", None) == self._cpu_cores
            and getattr(sandbox, "memory", None) == self._memory_gib
            and getattr(sandbox, "disk", None) == self._disk_gib
            and bool(str(getattr(sandbox, "id", "") or "").strip())
        )

    @staticmethod
    def _call_bounded(operation: str, callback: Callable[[], Any], timeout_seconds: int) -> Any:
        """Run an SDK call without a timeout parameter under a host-side deadline."""
        outcome: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=1)

        def invoke() -> None:
            try:
                outcome.put(("ok", callback()))
            except Exception as error:
                outcome.put(("error", error))

        thread = threading.Thread(
            target=invoke,
            name=f"kdo-daytona-{operation}",
            daemon=True,
        )
        thread.start()
        thread.join(timeout_seconds)
        if thread.is_alive():
            raise DaytonaRemoteTestProviderError(f"{operation}_timed_out")
        try:
            kind, value = outcome.get_nowait()
        except queue.Empty as exc:
            raise DaytonaRemoteTestProviderError(f"{operation}_outcome_missing") from exc
        if kind == "error":
            raise value
        return value

    def _stop_sandbox(self, client: Any, sandbox: Any) -> bool:
        # The pinned-source SDK exposes force=True on Sandbox.stop. Do not
        # silently downgrade to SIGTERM if that API is unavailable.
        stop = getattr(sandbox, "stop", None)
        if not callable(stop):
            return False
        try:
            stop(timeout=self._stop_timeout_seconds, force=True)
        except Exception:
            return False
        return _state_value(getattr(sandbox, "state", None)) in {"stopped", "destroyed"}

    def _confirm_sandbox_absent(self, client: Any, sandbox_id: str) -> bool:
        """Bound the SDK get call because this SDK surface has no timeout parameter."""
        try:
            remaining = self._call_bounded(
                "cleanup-verification",
                lambda: self._v0_api(client).get(sandbox_id),
                self._delete_timeout_seconds,
            )
        except Exception as error:
            return _not_found_error(error)
        return remaining is None

    def _cleanup_sandbox(self, client: Any, sandbox: Any) -> bool:
        sandbox_id = str(getattr(sandbox, "id", "") or "").strip()
        try:
            state = _state_value(getattr(sandbox, "state", None))
            if state not in {"stopped", "destroyed"}:
                self._stop_sandbox(client, sandbox)
        except Exception:
            pass
        try:
            self._v0_api(client).delete(sandbox, timeout=self._delete_timeout_seconds)
        except Exception:
            # The independent get below, not the delete response, decides cleanup.
            pass
        if not sandbox_id:
            return False
        return self._confirm_sandbox_absent(client, sandbox_id)

    def _execute_controlled(
        self,
        *,
        client: Any,
        sandbox: Any,
        command: str,
        cwd: str,
        timeout_seconds: int,
        cancellation_event: threading.Event,
    ) -> tuple[str, Any | None]:
        result_queue: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=1)

        def invoke() -> None:
            try:
                response = sandbox.process.exec(
                    command,
                    cwd=cwd,
                    env={"PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1"},
                    timeout=timeout_seconds,
                )
                result_queue.put(("ok", response))
            except Exception as error:
                result_queue.put(("error", error))

        thread = threading.Thread(
            target=invoke,
            name="kdo-daytona-test-command",
            daemon=True,
        )
        deadline = time.monotonic() + timeout_seconds
        thread.start()
        stop_reason: str | None = None
        while thread.is_alive():
            thread.join(0.05)
            if not thread.is_alive():
                break
            if cancellation_event.is_set():
                stop_reason = "cancelled"
                break
            if time.monotonic() >= deadline:
                stop_reason = "timed_out"
                break

        if stop_reason is not None:
            stop_confirmed = self._stop_sandbox(client, sandbox)
            thread.join(self._stop_timeout_seconds)
            if thread.is_alive() or not stop_confirmed:
                return "unknown", None
            return stop_reason, None

        try:
            kind, value = result_queue.get_nowait()
        except queue.Empty:
            return "unknown", None
        if kind != "ok":
            return "unknown", None
        if cancellation_event.is_set():
            return "cancelled", None
        return "completed", value

    @staticmethod
    def _extractor_command(workdir: str) -> tuple[str, str, str]:
        if not isinstance(workdir, str) or not workdir.startswith("/") or "\x00" in workdir:
            raise DaytonaRemoteTestProviderError("daytona_working_directory_invalid")
        root = PurePosixPath(workdir)
        if any(part in {"", ".", ".."} for part in root.parts[1:]):
            raise DaytonaRemoteTestProviderError("daytona_working_directory_invalid")
        archive_path = posixpath.join(workdir, _ARCHIVE_NAME)
        workspace_path = posixpath.join(workdir, "kdo-workspace")
        script = _EXTRACT_SCRIPT.replace("__ARCHIVE_PATH__", json.dumps(archive_path)).replace(
            "__WORKSPACE_PATH__", json.dumps(workspace_path)
        )
        return "python -c " + shlex.quote(script), archive_path, workspace_path

    def _test_runner_command(self, profile: str, timeout_seconds: int) -> str:
        args = _ALLOWED_TEST_COMMANDS.get(profile)
        if not isinstance(args, list) or not args:
            raise DaytonaRemoteTestProviderError("host_selected_test_profile_not_allowlisted")
        script = (
            _TEST_RUNNER_SCRIPT
            .replace("__COMMAND_JSON__", json.dumps(args))
            .replace("__TIMEOUT_SECONDS__", str(timeout_seconds))
            .replace("__OUTPUT_LIMIT__", str(self._output_limit))
        )
        return "python -c " + shlex.quote(script)


    def apply_patch(
        self,
        workspace_path: str,
        patch_text: str,
        *,
        cancellation_event: threading.Event | None = None,
    ) -> Mapping[str, Any]:
        """Verify patch application inside Daytona, then mirror the authorized diff into KDO's task worktree.

        The remote sandbox receives only a bounded, secret-conscious workspace
        archive and a host-validated unified diff. The remote Git operation is
        non-networked. After the sandbox is independently confirmed deleted,
        KDO mirrors the same diff into its existing Git worktree using the
        non-shell Git primitive. This mirror step executes no repository code.
        """
        from pathlib import Path
        from services.kdo_engineering_phase16_12_container_worker import DockerWorkspaceRunner
        from services.kdo_engineering_repository import apply_patch as apply_repository_patch

        event = cancellation_event if cancellation_event is not None else threading.Event()
        if not isinstance(event, threading.Event):
            raise DaytonaRemoteTestProviderError("cancellation_event_invalid")
        if not isinstance(workspace_path, str) or not workspace_path.strip():
            raise DaytonaRemoteTestProviderError("task_workspace_required")
        if not isinstance(patch_text, str) or not patch_text.strip():
            raise DaytonaRemoteTestProviderError("patch_text_required")
        if "\x00" in patch_text or len(patch_text.encode("utf-8")) > 2_000_000:
            raise DaytonaRemoteTestProviderError("patch_text_invalid_or_too_large")
        if event.is_set():
            return {
                "status": "cancelled", "exit_code": None,
                "execution_started": False, "workspace_mutation": "not_started",
                "authoritative": True, "container_cleanup": "not_required",
            }

        workspace = Path(workspace_path).resolve()
        try:
            DockerWorkspaceRunner._validate_patch_targets(workspace, patch_text)
        except Exception as error:
            raise DaytonaRemoteTestProviderError("patch_path_not_allowed") from error

        try:
            bundle = TaskWorkspacePackager(
                managed_root=workspace.parent,
            ).package(workspace)
            self._workspace_validator.validate(bundle.archive)
        except Exception as error:
            raise DaytonaRemoteTestProviderError("patch_workspace_package_invalid") from error

        client = None
        sandbox = None
        execution_id = None
        remote_status = "unknown"
        remote_exit_code = None
        remote_stdout = ""
        remote_stderr = ""
        cleanup_confirmed = False
        try:
            client = self._client()
            params = self._create_params()
            if not self._params_match_safety_contract(
                params, cpu=self._cpu_cores, memory=self._memory_gib, disk=self._disk_gib,
            ):
                raise DaytonaRemoteTestProviderError("daytona_sandbox_policy_parameters_invalid")
            sandbox = self._v0_api(client).create(params, timeout=self._create_timeout_seconds)
            execution_id = str(getattr(sandbox, "id", "") or "") or None
            refresh = getattr(sandbox, "refresh_data", None)
            if not callable(refresh):
                raise DaytonaRemoteTestProviderError("daytona_sandbox_policy_refresh_unavailable")
            self._call_bounded("patch-sandbox-policy-refresh", refresh, self._create_timeout_seconds)
            if not self._sandbox_matches_safety_contract(sandbox):
                raise DaytonaRemoteTestProviderError("daytona_sandbox_policy_not_confirmed")
            if event.is_set():
                remote_status = "cancelled"
            else:
                workdir = self._call_bounded(
                    "patch-sandbox-working-directory", sandbox.get_work_dir,
                    self._create_timeout_seconds,
                )
                extract_command, archive_path, remote_workspace = self._extractor_command(workdir)
                filesystem = getattr(sandbox, "fs", None)
                upload = getattr(filesystem, "upload_file_stream", None)
                if not callable(upload):
                    raise DaytonaRemoteTestProviderError("daytona_cancellable_upload_api_unavailable")
                upload(
                    bundle.archive, archive_path,
                    timeout=self._upload_timeout_seconds, cancel_event=event,
                )
                if event.is_set():
                    remote_status = "cancelled"
                else:
                    extract_kind, extract_result = self._execute_controlled(
                        client=client, sandbox=sandbox, command=extract_command,
                        cwd=workdir, timeout_seconds=min(30, self._create_timeout_seconds),
                        cancellation_event=event,
                    )
                    if extract_kind == "cancelled":
                        remote_status = "cancelled"
                    elif extract_kind != "completed":
                        remote_status = "unknown"
                    elif getattr(extract_result, "exit_code", None) != 0:
                        remote_status = "failed"
                        remote_exit_code = getattr(extract_result, "exit_code", None)
                        remote_stdout = str(getattr(extract_result, "result", "") or "")
                    elif event.is_set():
                        remote_status = "cancelled"
                    else:
                        patch_path = posixpath.join(workdir, ".kdo-worker.patch")
                        upload(
                            patch_text.encode("utf-8"), patch_path,
                            timeout=self._upload_timeout_seconds, cancel_event=event,
                        )
                        command = (
                            "git init -q && "
                            "git -c user.name=KDO -c user.email=kdo-worker@invalid add -A && "
                            "git -c user.name=KDO -c user.email=kdo-worker@invalid "
                            "commit --allow-empty -qm KDO_BASELINE && "
                            "git apply --check --whitespace=error "
                            + shlex.quote(patch_path)
                            + " && git apply --whitespace=error "
                            + shlex.quote(patch_path)
                        )
                        apply_kind, apply_result = self._execute_controlled(
                            client=client, sandbox=sandbox, command=command,
                            cwd=remote_workspace, timeout_seconds=min(60, self._create_timeout_seconds),
                            cancellation_event=event,
                        )
                        if apply_kind == "cancelled":
                            remote_status = "cancelled"
                        elif apply_kind != "completed":
                            remote_status = "unknown"
                        else:
                            remote_exit_code = getattr(apply_result, "exit_code", None)
                            remote_stdout = str(getattr(apply_result, "result", "") or "")
                            remote_status = "passed" if remote_exit_code == 0 else "failed"
        except Exception as error:
            remote_status = "cancelled" if event.is_set() else "unknown"
            remote_stderr = type(error).__name__
        finally:
            if sandbox is not None and client is not None:
                cleanup_confirmed = self._cleanup_sandbox(client, sandbox)

        if not cleanup_confirmed:
            return {
                "status": "outcome_unknown", "exit_code": None,
                "execution_id": execution_id, "container_cleanup": "unconfirmed", "sandbox_cleanup": "unconfirmed",
                "remote_status": remote_status, "stdout": remote_stdout[-self._output_limit:],
                "stderr": remote_stderr[-self._output_limit:], "authoritative": False,
            }
        if remote_status != "passed" or event.is_set():
            return {
                "status": "cancelled" if event.is_set() else remote_status,
                "exit_code": None if event.is_set() else remote_exit_code,
                "execution_id": execution_id, "container_cleanup": "confirmed", "sandbox_cleanup": "confirmed",
                "remote_status": remote_status, "stdout": remote_stdout[-self._output_limit:],
                "stderr": remote_stderr[-self._output_limit:], "authoritative": True,
            }

        # The remote apply has succeeded and its sandbox is gone. Mirror only
        # the same already-authorized diff into KDO's managed Git worktree.
        if event.is_set():
            return {
                "status": "cancelled", "exit_code": None,
                "execution_id": execution_id, "container_cleanup": "confirmed",
                "sandbox_cleanup": "confirmed", "workspace_mutation": "not_started",
                "authoritative": True,
            }
        mirrored = apply_repository_patch(workspace, patch_text)
        if mirrored.status == "timed_out":
            return {
                "status": "outcome_unknown", "exit_code": None,
                "execution_id": execution_id, "container_cleanup": "confirmed",
                "sandbox_cleanup": "confirmed", "workspace_mirror": "outcome_unknown",
                "authoritative": False,
            }
        if mirrored.status != "passed" or mirrored.exit_code != 0:
            return {
                "status": "failed", "exit_code": mirrored.exit_code,
                "execution_id": execution_id, "container_cleanup": "confirmed",
                "remote_status": "passed", "sandbox_cleanup": "confirmed", "stdout": str(mirrored.stdout)[-self._output_limit:],
                "stderr": str(mirrored.stderr)[-self._output_limit:],
                "authoritative": True, "workspace_mirror": "failed",
            }
        if event.is_set():
            return {
                "status": "outcome_unknown", "exit_code": None,
                "execution_id": execution_id, "container_cleanup": "confirmed",
                "sandbox_cleanup": "confirmed", "workspace_mirror": "completed_during_cancellation",
                "authoritative": False,
            }
        return {
            "status": "passed", "exit_code": 0,
            "execution_id": execution_id, "container_cleanup": "confirmed", "sandbox_cleanup": "confirmed",
            "remote_status": "passed", "stdout": remote_stdout[-self._output_limit:],
            "stderr": remote_stderr[-self._output_limit:],
            "authoritative": True, "workspace_mirror": "confirmed",
            "patch_sha256": hashlib.sha256(patch_text.encode("utf-8")).hexdigest(),
            "workspace_sha256": bundle.sha256,
            "evidence_authority": "daytona_remote_patch_verified_and_kdo_worktree_mirrored",
        }


    def run_tests(self, request: EngineeringTestRequest) -> Mapping[str, Any]:
        """Upload one bounded workspace, run one allowlisted test profile, then delete the sandbox."""
        if not isinstance(request, EngineeringTestRequest):
            raise DaytonaRemoteTestProviderError("engineering_test_request_required")
        if request.test_profile not in _ALLOWED_TEST_COMMANDS:
            raise DaytonaRemoteTestProviderError("host_selected_test_profile_not_allowlisted")
        if request.cancellation_event.is_set():
            return {
                "status": "cancelled",
                "exit_code": None,
                "stdout": "",
                "stderr": "cancelled_before_sandbox_creation",
                "workspace_sha256": request.workspace_sha256,
                "execution_id": None,
                "cleanup_confirmed": True,
                "authoritative": False,
            }

        # Validate archive members and manifest before any provider allocation.
        try:
            self._workspace_validator.validate(request.workspace_archive)
        except Exception as error:
            return {
                "status": "unknown",
                "exit_code": None,
                "stdout": "",
                "stderr": type(error).__name__,
                "workspace_sha256": request.workspace_sha256,
                "execution_id": None,
                "cleanup_confirmed": True,
                "authoritative": False,
            }

        client = None
        sandbox = None
        execution_id: str | None = None
        status = "unknown"
        exit_code: int | None = None
        stdout = ""
        stderr = ""
        cleanup_confirmed = False
        try:
            client = self._client()
            params = self._create_params()
            if not self._params_match_safety_contract(
                params,
                cpu=self._cpu_cores,
                memory=self._memory_gib,
                disk=self._disk_gib,
            ):
                raise DaytonaRemoteTestProviderError("daytona_sandbox_policy_parameters_invalid")
            sandbox = self._v0_api(client).create(params, timeout=self._create_timeout_seconds)
            execution_id = str(getattr(sandbox, "id", "") or "") or None
            refresh = getattr(sandbox, "refresh_data", None)
            if not callable(refresh):
                raise DaytonaRemoteTestProviderError("daytona_sandbox_policy_refresh_unavailable")
            try:
                self._call_bounded(
                    "sandbox-policy-refresh",
                    refresh,
                    self._create_timeout_seconds,
                )
            except Exception as error:
                raise DaytonaRemoteTestProviderError(
                    "daytona_sandbox_policy_refresh_failed_or_timed_out"
                ) from error
            if not self._sandbox_matches_safety_contract(sandbox):
                raise DaytonaRemoteTestProviderError("daytona_sandbox_policy_not_confirmed")
            if request.cancellation_event.is_set():
                status = "cancelled"
            else:
                workdir = self._call_bounded(
                    "sandbox-working-directory",
                    sandbox.get_work_dir,
                    self._create_timeout_seconds,
                )
                extract_command, archive_path, workspace_path = self._extractor_command(workdir)
                upload = getattr(getattr(sandbox, "fs", None), "upload_file_stream", None)
                if not callable(upload):
                    raise DaytonaRemoteTestProviderError("daytona_cancellable_upload_api_unavailable")
                upload(
                    request.workspace_archive,
                    archive_path,
                    timeout=self._upload_timeout_seconds,
                    cancel_event=request.cancellation_event,
                )
                if request.cancellation_event.is_set():
                    status = "cancelled"
                else:
                    extract_kind, extract_result = self._execute_controlled(
                        client=client,
                        sandbox=sandbox,
                        command=extract_command,
                        cwd=workdir,
                        timeout_seconds=min(30, request.timeout_seconds),
                        cancellation_event=request.cancellation_event,
                    )
                    if extract_kind == "cancelled":
                        status = "cancelled"
                    elif extract_kind == "timed_out":
                        status = "timed_out"
                    elif extract_kind != "completed":
                        status = "unknown"
                    elif getattr(extract_result, "exit_code", None) != 0:
                        status = "failed"
                        exit_code = getattr(extract_result, "exit_code", None)
                        stdout = str(getattr(extract_result, "result", "") or "")
                    else:
                        test_kind, test_result = self._execute_controlled(
                            client=client,
                            sandbox=sandbox,
                            command=self._test_runner_command(
                                request.test_profile, request.timeout_seconds,
                            ),
                            cwd=workspace_path,
                            timeout_seconds=request.timeout_seconds + 10,
                            cancellation_event=request.cancellation_event,
                        )
                        if test_kind == "cancelled":
                            status = "cancelled"
                        elif test_kind == "timed_out":
                            status = "timed_out"
                        elif test_kind != "completed":
                            status = "unknown"
                        else:
                            wrapper_exit = getattr(test_result, "exit_code", None)
                            raw_payload = getattr(test_result, "result", "")
                            try:
                                payload = json.loads(str(raw_payload or ""))
                            except (TypeError, ValueError):
                                payload = None
                            if (
                                wrapper_exit != 0
                                or not isinstance(payload, Mapping)
                                or payload.get("marker") != "KDO_DAYTONA_TEST_RUNNER_V1"
                                or not isinstance(payload.get("stdout", ""), str)
                                or not isinstance(payload.get("stderr", ""), str)
                            ):
                                self._stop_sandbox(client, sandbox)
                                status = "unknown"
                            elif payload.get("status") == "timed_out":
                                stop_confirmed = self._stop_sandbox(client, sandbox)
                                status = "timed_out" if stop_confirmed else "unknown"
                                stdout = payload["stdout"]
                                stderr = payload["stderr"]
                            elif payload.get("status") != "completed":
                                self._stop_sandbox(client, sandbox)
                                status = "unknown"
                                stderr = payload["stderr"]
                            else:
                                raw_exit = payload.get("exit_code")
                                valid_exit = isinstance(raw_exit, int) and not isinstance(raw_exit, bool)
                                exit_code = raw_exit if valid_exit else None
                                stdout = payload["stdout"]
                                stderr = payload["stderr"]
                                if not valid_exit:
                                    self._stop_sandbox(client, sandbox)
                                    status = "unknown"
                                else:
                                    status = "passed" if exit_code == 0 else "failed"
        except Exception as error:
            status = "cancelled" if request.cancellation_event.is_set() else "unknown"
            stderr = type(error).__name__
        finally:
            if sandbox is not None and client is not None:
                cleanup_confirmed = self._cleanup_sandbox(client, sandbox)

        if not cleanup_confirmed:
            status = "unknown"
        if status in {"cancelled", "timed_out"}:
            exit_code = None
        return {
            "status": status,
            "exit_code": exit_code,
            "stdout": stdout[-self._output_limit:],
            "stderr": stderr[-self._output_limit:],
            "workspace_sha256": request.workspace_sha256,
            "execution_id": execution_id,
            "cleanup_confirmed": cleanup_confirmed,
            "authoritative": False,
        }
