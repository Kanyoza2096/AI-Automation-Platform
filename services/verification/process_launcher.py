"""Root supervisor for the isolated in-container verifier process.

The only code path that reads the verifier secret file is this supervisor.
It passes a strict, minimal environment to a dedicated unprivileged UID.
The supervisor and verifier code are loaded from the immutable root-owned
/opt/kdo-supervisor source tree, never the botuser-writable /app tree.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import signal
import sys
import threading
from pathlib import Path
from typing import Any

from services.verification.runtime import (
    DPOP_REDIS_TOKEN_ENV,
    REQUIRED_ENVIRONMENT,
    VerificationRuntimeConfig,
    VerificationRuntimeConfigurationError,
)

SECRET_FILE = Path("/etc/secrets/kdo-verification.json")
VERIFIER_UID = 1001
VERIFIER_GID = 1001
PORT = "10001"

# Only provider credentials and harmless provider controls required by the
# independent reviewer are inherited. No general platform environment passes.
REVIEWER_ENV_ALLOWLIST = frozenset({
    "NVIDIA_NIM_API_KEY", "NVIDIA_API_KEY", "NVIDIA_NIM_BASE_URL",
    "NVIDIA_NIM_TIMEOUT", "KDO_AI_NVIDIA_NIM_ENABLED",
    "CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_API_TOKEN",
    "CLOUDFLARE_AI_TIMEOUT", "KDO_AI_CLOUDFLARE_ENABLED",
    "GEMINI_API_KEY", "GEMINI_KEY", "GOOGLE_API_KEY", "GEMINI_AI_TIMEOUT",
    "KDO_AI_FABRIC_DISABLED", "LLM_DAILY_TOKEN_BUDGET",
    "LLM_CIRCUIT_FAILURES", "LLM_CIRCUIT_OPEN_SECONDS",
})


def _load_config() -> dict[str, str]:
    metadata = SECRET_FILE.stat()
    mode = metadata.st_mode & 0o777
    # Render Docker secret files can be group-owned by GID 1000 so the
    # service user can access them. This root supervisor reads the file before
    # launching the verifier, then clears supplementary groups and drops to
    # UID/GID 1001; the verifier never receives filesystem access to the file.
    # Accept only root ownership, the documented Render group, and restrictive
    # modes with no permissions for "other".
    if (
        metadata.st_uid != 0
        or metadata.st_gid not in {0, 1000}
        or mode not in {0o400, 0o440, 0o600, 0o640}
    ):
        raise ValueError("verifier_secret_file_permissions_invalid")
    if metadata.st_size > 65536:
        raise ValueError("verifier_secret_file_too_large")

    # Read once so the fingerprint and parsed document always describe the
    # same mounted bytes. The digest is diagnostic only; never log file data.
    payload = SECRET_FILE.read_bytes()
    fingerprint = hashlib.sha256(payload).hexdigest()
    try:
        document = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(
            "verifier_secret_file_utf8_invalid "
            f"bytes={len(payload)} sha256={fingerprint}"
        ) from exc

    def reject_duplicate_members(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("verifier_secret_file_duplicate_key")
            result[key] = value
        return result

    try:
        raw = json.loads(document, object_pairs_hook=reject_duplicate_members)
    except json.JSONDecodeError as exc:
        raise ValueError(
            "verifier_secret_file_json_invalid "
            f"line={exc.lineno} column={exc.colno} position={exc.pos} "
            f"bytes={len(payload)} sha256={fingerprint}"
        ) from exc

    if not isinstance(raw, dict):
        raise ValueError("verifier_secret_file_must_be_object")
    allowed = set(REQUIRED_ENVIRONMENT) | {
        "KDO_VERIFICATION_REVIEWER_CALLER",
        "KDO_VERIFICATION_REVIEWER_ALLOWED_PROVIDERS",
        "KDO_VERIFICATION_REVIEWER_MAX_TOKENS",
        "KDO_VERIFICATION_MAX_CHAIN_RECORDS",
        DPOP_REDIS_TOKEN_ENV,
    }
    unknown = set(raw) - allowed
    if unknown:
        raise ValueError("verifier_secret_file_contains_unknown_keys")
    if any(not isinstance(k, str) or not isinstance(v, str) for k, v in raw.items()):
        raise ValueError("verifier_secret_file_values_must_be_strings")
    missing = set(REQUIRED_ENVIRONMENT) - set(raw)
    if missing:
        raise ValueError("verifier_secret_file_missing_required_keys")
    # Reuse the runtime's strict format and origin validation before exec.
    VerificationRuntimeConfig.from_environment(raw)
    return raw


def _safe_validation_reason(exc: Exception) -> str:
    """Return diagnostic categories only; never include secret-file values."""
    if isinstance(exc, VerificationRuntimeConfigurationError):
        details = []
        if exc.missing:
            details.append("missing_keys=" + ",".join(sorted(exc.missing)))
        if exc.invalid:
            details.append("invalid_keys=" + ",".join(sorted(exc.invalid)))
        return "runtime_config_invalid " + " ".join(details)
    if isinstance(exc, json.JSONDecodeError):
        # Position metadata helps distinguish a BOM/encoding issue from a
        # truncated or malformed mounted secret file. Never log source text.
        return (
            "json_invalid "
            f"line={exc.lineno} column={exc.colno} position={exc.pos}"
        )
    if isinstance(exc, OSError):
        return f"file_io_error errno={exc.errno}"
    if isinstance(exc, ValueError):
        code = str(exc)
        if code.startswith("verifier_secret_file_"):
            return code
    return "configuration_invalid"


def _child_environment(config: dict[str, str]) -> dict[str, str]:
    env = {
        key: value for key, value in os.environ.items()
        if key in REVIEWER_ENV_ALLOWLIST
    }
    env.update(config)
    # Never inherit a broad gateway caller allowlist into the verifier.
    env["LLM_ALLOWED_CALLERS"] = "verification_reviewer"
    env["PORT"] = PORT
    env["KDO_VERIFICATION_BIND_HOST"] = "127.0.0.1"
    env["PYTHONUNBUFFERED"] = "1"
    env["PATH"] = "/usr/local/bin:/usr/bin:/bin"
    env["HOME"] = "/home/kdo-verifier"
    env["PYTHONPATH"] = "/opt/kdo-supervisor"
    return env


_child_pid: int | None = None
_stop_requested = False
_stop_event = threading.Event()


def _arm_parent_death_signal(expected_parent_pid: int) -> None:
    """Make the unprivileged verifier terminate if its supervisor is killed.

    The supervisor intentionally lacks CAP_KILL over the verifier UID, so it
    must not try to signal the child directly. Linux delivers SIGTERM when the
    parent exits. Check the parent PID after arming to close the fork/prctl race.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGTERM, 0, 0, 0) != 0:  # PR_SET_PDEATHSIG
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    if os.getppid() != expected_parent_pid:
        os._exit(128 + signal.SIGTERM)


def _forward_signal(signum: int, _frame: Any) -> None:
    global _stop_requested
    _stop_requested = True
    _stop_event.set()
    if _child_pid is not None:
        # The child has PR_SET_PDEATHSIG armed. Exiting the supervisor lets
        # the kernel deliver SIGTERM without requiring cross-UID CAP_KILL.
        os._exit(128 + signum)


def main() -> None:
    global _child_pid
    if os.geteuid() != 0:
        raise SystemExit("kdo_verification_supervisor_requires_root")

    signal.signal(signal.SIGTERM, _forward_signal)
    signal.signal(signal.SIGINT, _forward_signal)

    disabled_reason: str | None = None
    while not _stop_requested:
        try:
            if not SECRET_FILE.is_file():
                if disabled_reason != "absent":
                    print("kdo_verification_disabled: dedicated secret file absent", flush=True)
                disabled_reason = "absent"
                _stop_event.wait(30)
                continue
            config = _load_config()
            child_env = _child_environment(config)
            disabled_reason = None
        except (OSError, ValueError, json.JSONDecodeError, VerificationRuntimeConfigurationError) as exc:
            reason = _safe_validation_reason(exc)
            if disabled_reason != reason:
                print(f"kdo_verification_disabled: {reason}", flush=True)
            disabled_reason = reason
            _stop_event.wait(30)
            continue

        if _stop_requested:
            break

        supervisor_pid = os.getpid()
        pid = os.fork()
        if pid == 0:
            try:
                os.chdir("/opt/kdo-supervisor")
                os.setgroups([])
                os.setgid(VERIFIER_GID)
                os.setuid(VERIFIER_UID)
                _arm_parent_death_signal(supervisor_pid)
                os.execve(
                    sys.executable,
                    [sys.executable, "-m", "services.verification"],
                    child_env,
                )
            except BaseException:
                os._exit(127)

        _child_pid = pid
        # A signal can arrive between fork() returning and _child_pid being
        # assigned. In that narrow window the handler records the request;
        # exit now so the child's parent-death signal performs the shutdown.
        if _stop_requested:
            os._exit(128 + signal.SIGTERM)
        _, status = os.waitpid(pid, 0)
        _child_pid = None
        if _stop_requested:
            break
        if os.WIFEXITED(status):
            code = os.WEXITSTATUS(status)
        elif os.WIFSIGNALED(status):
            code = 128 + os.WTERMSIG(status)
        else:
            code = 1
        print(f"kdo_verification_process_exited: code={code}; restarting after backoff", flush=True)
        _stop_event.wait(5)


if __name__ == "__main__":
    main()
