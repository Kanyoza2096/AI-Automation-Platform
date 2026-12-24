"""Drop privileges before exec'ing the existing KDO web and worker processes.

Honcho runs as root so this launcher can drop each workload to its dedicated
UID/GID. Root-launched code is loaded from the immutable /opt/kdo-supervisor
tree; ordinary app workloads return to /app only after privileges have been
dropped.

Verifier configuration is no longer read from a dedicated secret file. The web
process hosts the verifier in-process and inherits ``KDO_VERIFICATION_*`` from
the service environment exactly like the rest of the backend configuration. The
worker process never receives those variables.
"""
from __future__ import annotations

import os
import sys

WEB_UID = 1000
WORKER_UID = 1003
APP_GID = 1002

VERIFIER_ENV_PREFIX = "KDO_VERIFICATION_"
LLM_ALLOWED_CALLERS_ENV = "LLM_ALLOWED_CALLERS"
REVIEWER_CALLER = "verification_reviewer"

COMMANDS = {
    "web": [
        "gunicorn", "main:app", "--worker-class",
        "uvicorn.workers.UvicornWorker", "--workers", "1",
        "--timeout", "120", "--bind",
    ],
    "worker": [sys.executable, "-m", "services.kdo_engineering_worker_process"],
}


def _has_verifier_configuration(env: dict[str, str]) -> bool:
    return any(key.startswith(VERIFIER_ENV_PREFIX) for key in env)


def _ensure_reviewer_caller(env: dict[str, str]) -> None:
    """Permit the verifier's declared LLM caller without removing others.

    The web process now hosts the verifier. If the deployment overrides
    ``LLM_ALLOWED_CALLERS``, the verifier reviewer's policy tag must still be
    accepted, exactly as the former standalone verifier process arranged.
    Existing entries are preserved; wildcard policies are left untouched. An
    unset variable keeps the gateway default, which already allows the caller.
    """
    raw = (env.get(LLM_ALLOWED_CALLERS_ENV) or "").strip()
    if not raw:
        return
    entries = [item.strip() for item in raw.split(",") if item.strip()]
    lowered = {item.lower() for item in entries}
    if REVIEWER_CALLER in lowered or "*" in lowered or "all" in lowered:
        return
    env[LLM_ALLOWED_CALLERS_ENV] = ",".join([*entries, REVIEWER_CALLER])
    print("kdo_verification_caller_policy: added=verification_reviewer", flush=True)


def main() -> None:
    if os.geteuid() != 0:
        raise SystemExit("kdo_process_launcher_requires_root_supervisor")
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        raise SystemExit("kdo_process_launcher_invalid_target")

    target = sys.argv[1]
    env = {
        key: value for key, value in os.environ.items()
        if key not in {"PYTHONPATH", "PYTHONHOME"}
    }
    if target == "web":
        port = str(env.get("PORT") or "10000").strip()
        if not port.isdigit() or not 1 <= int(port) <= 65535:
            raise SystemExit("kdo_web_port_invalid")
        if _has_verifier_configuration(env):
            _ensure_reviewer_caller(env)
        command = [*COMMANDS[target], f"0.0.0.0:{port}"]
    else:
        # Least privilege: the engineering worker never needs verifier keys.
        env = {
            key: value for key, value in env.items()
            if not key.startswith(VERIFIER_ENV_PREFIX)
        }
        command = COMMANDS[target]

    os.setgroups([])
    os.setgid(APP_GID)
    os.setuid(WEB_UID if target == "web" else WORKER_UID)
    env["HOME"] = "/home/botuser" if target == "web" else "/home/kdo-worker"
    os.chdir("/app")
    os.execvpe(command[0], command, env)


if __name__ == "__main__":
    main()
