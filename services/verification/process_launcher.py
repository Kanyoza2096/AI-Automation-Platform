"""Root supervisor for the optional standalone verifier process.

The verifier normally runs in-process on the main application. This supervisor
remains for operators who want the verifier in its own process, but it no longer
reads a dedicated secret file: configuration is inherited from the process
environment exactly like the main backend, validated once, and handed to a
dedicated unprivileged UID. The supervisor and verifier code are loaded from the
immutable root-owned /opt/kdo-supervisor source tree, never the botuser-writable
/app tree.
"""
from __future__ import annotations

import ctypes
import os
import signal
import sys
import threading
from typing import Any, Mapping

from services.verification.runtime import (
    DPOP_REDIS_TOKEN_ENV,
    MAX_CHAIN_RECORDS_ENV,
    REQUIRED_ENVIRONMENT,
    REVIEWER_CALLER_ENV,
    REVIEWER_MAX_TOKENS_ENV,
    REVIEWER_PROVIDERS_ENV,
    VerificationRuntimeConfig,
    VerificationRuntimeConfigurationError,
)

VERIFIER_UID = 1001
VERIFIER_GID = 1001
PORT = "10001"
BIND_HOST_ENV = "KDO_VERIFICATION_BIND_HOST"

KNOWN_ENVIRONMENT = (
    *REQUIRED_ENVIRONMENT,
    DPOP_REDIS_TOKEN_ENV,
    REVIEWER_CALLER_ENV,
    REVIEWER_PROVIDERS_ENV,
    REVIEWER_MAX_TOKENS_ENV,
    MAX_CHAIN_RECORDS_ENV,
)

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


def _load_config(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return the verifier variables present in the process environment.

    ``VerificationRuntimeConfig.from_environment`` performs the strict typed
    validation and raises when a required value is missing or malformed. Only
    variable names, never values, appear in the raised error.
    """
    source = os.environ if environ is None else environ
    VerificationRuntimeConfig.from_environment(source)
    return {
        name: str(source[name]).strip()
        for name in KNOWN_ENVIRONMENT
        if str(source.get(name) or "").strip()
    }


def _safe_validation_reason(exc: Exception) -> str:
    """Return diagnostic categories only; never include configuration values."""
    if isinstance(exc, VerificationRuntimeConfigurationError):
        details = []
        if exc.missing:
            details.append("missing_keys=" + ",".join(sorted(exc.missing)))
        if exc.invalid:
            details.append("invalid_keys=" + ",".join(sorted(exc.invalid)))
        return "runtime_config_invalid " + " ".join(details)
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
    env[BIND_HOST_ENV] = "127.0.0.1"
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

    try:
        config = _load_config()
    except (VerificationRuntimeConfigurationError, ValueError) as exc:
        # Configuration comes from the process environment, so a bad value will
        # not fix itself. Fail closed instead of running without a verifier.
        print(
            f"kdo_verification_disabled: {_safe_validation_reason(exc)}",
            flush=True,
        )
        raise SystemExit(1)
    child_env = _child_environment(config)

    while not _stop_requested:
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
