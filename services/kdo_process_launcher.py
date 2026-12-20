"""Drop privileges before exec'ing the existing KDO web and worker processes.

Honcho runs as root solely so the verifier launcher can read its dedicated
Render secret file. Root-launched code is loaded from the immutable
/opt/kdo-supervisor tree; ordinary app workloads return to /app only after
privileges have been dropped.
"""
from __future__ import annotations

import os
import sys

WEB_UID = 1000
WORKER_UID = 1003
APP_GID = 1002

VERIFIER_ENV_PREFIX = "KDO_VERIFICATION_"

COMMANDS = {
    "web": [
        "gunicorn", "main:app", "--worker-class",
        "uvicorn.workers.UvicornWorker", "--workers", "1",
        "--timeout", "120", "--bind",
    ],
    "worker": [sys.executable, "-m", "services.kdo_engineering_worker_process"],
}


def _verifier_environment() -> dict[str, str]:
    """Read the dedicated verifier secret file as root for the web process.

    The main web process now hosts the verifier in-process, so it needs the
    verifier configuration that the separate verifier process used to receive.
    Only the root supervisor reads the file; the values are handed to the web
    process through its exec environment and never logged.

    The worker process does not receive them. When the file is absent or
    invalid the web process starts without verifier configuration and the
    in-process verifier fails closed with 503 responses.
    """
    try:
        from services.verification import process_launcher as verifier_launcher
    except Exception as exc:
        print(
            f"kdo_verification_config_unavailable: import_error={type(exc).__name__}",
            flush=True,
        )
        return {}

    if not verifier_launcher.SECRET_FILE.is_file():
        return {}
    try:
        return dict(verifier_launcher._load_config())
    except Exception as exc:
        reason = verifier_launcher._safe_validation_reason(exc)
        print(f"kdo_verification_config_unavailable: {reason}", flush=True)
        return {}


def main() -> None:
    if os.geteuid() != 0:
        raise SystemExit("kdo_process_launcher_requires_root_supervisor")
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        raise SystemExit("kdo_process_launcher_invalid_target")

    target = sys.argv[1]
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith(VERIFIER_ENV_PREFIX)
        and key not in {"PYTHONPATH", "PYTHONHOME"}
    }
    if target == "web":
        port = str(env.get("PORT") or "10000").strip()
        if not port.isdigit() or not 1 <= int(port) <= 65535:
            raise SystemExit("kdo_web_port_invalid")
        env.update(_verifier_environment())
        command = [*COMMANDS[target], f"0.0.0.0:{port}"]
    else:
        command = COMMANDS[target]

    os.setgroups([])
    os.setgid(APP_GID)
    os.setuid(WEB_UID if target == "web" else WORKER_UID)
    env["HOME"] = "/home/botuser" if target == "web" else "/home/kdo-worker"
    os.chdir("/app")
    os.execvpe(command[0], command, env)


if __name__ == "__main__":
    main()
