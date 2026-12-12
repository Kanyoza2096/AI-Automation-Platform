"""Render Web Service wrapper for the dedicated KDO Engineering Worker.

This process exposes only generic liveness/readiness responses. The worker runs
as a child process using the existing governed bootstrap. Liveness deliberately
does not imply readiness or authorization to execute jobs.
"""
from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from services.worker_health_evidence import (
    ENGINEERING_WORKER_HEALTH_DEFAULT,
    read_health_evidence,
)

LOG = logging.getLogger("kdo.engineering.worker.web")
MAX_EVIDENCE_AGE_SECONDS = 45.0


class Supervisor:
    def __init__(self, environ: dict[str, str] | None = None) -> None:
        self.environ = dict(os.environ if environ is None else environ)
        self.worker_id = self.environ.get("KDO_ENGINEERING_WORKER_ID", "").strip()
        self.evidence_path = self.environ.get(
            "KDO_ENGINEERING_HEALTH_EVIDENCE_FILE", ENGINEERING_WORKER_HEALTH_DEFAULT
        )
        self.enabled = self.environ.get(
            "KDO_ENGINEERING_WORKER_ENABLED", ""
        ).strip().lower() == "true"
        self.child: subprocess.Popen[bytes] | None = None
        self.diagnostic_thread: threading.Thread | None = None
        self.started = False
        self.lock = threading.Lock()

    def _run_auth_diagnostic(self) -> None:
        """Run only the bounded one-shot auth check; never start the worker."""
        try:
            result = subprocess.run(
                [sys.executable, "-m", "scripts.engineering_workload_auth_diagnostic"],
                env=self.environ,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=45,
                check=False,
            )
            output = (result.stdout or "").strip()
            if output:
                # The diagnostic emits a deliberately sanitized single JSON
                # record; never log stderr or environment/credential values.
                LOG.info("Engineering workload auth diagnostic result: %s", output[:2000])
            LOG.info(
                "Engineering workload auth diagnostic process completed: exit_code=%s",
                result.returncode,
            )
        except subprocess.TimeoutExpired:
            LOG.error("Engineering workload auth diagnostic failed: timeout")
        except Exception as exc:
            LOG.error(
                "Engineering workload auth diagnostic failed: error=%s",
                type(exc).__name__,
            )

    def start(self) -> None:
        with self.lock:
            if self.started:
                raise RuntimeError("worker_supervisor_already_started")
            self.started = True
            # The opt-in diagnostic is an independent one-shot subprocess. It
            # runs while the actual worker remains disabled, and does not
            # construct the host or touch the job queue.
            diagnostic_enabled = self.environ.get(
                "KDO_ENGINEERING_WORKLOAD_AUTH_DIAGNOSTIC", ""
            ).strip().lower() == "true"
            if not self.enabled and diagnostic_enabled:
                self.diagnostic_thread = threading.Thread(
                    target=self._run_auth_diagnostic,
                    name="kdo-engineering-auth-diagnostic",
                    daemon=True,
                )
                self.diagnostic_thread.start()
            # The worker itself is started only when its separate execution
            # switch is explicitly enabled.
            if self.enabled:
                self.child = subprocess.Popen(
                    [sys.executable, "-m", "services.kdo_engineering_worker_process"],
                    env=self.environ,
                    stdin=subprocess.DEVNULL,
                    stdout=None,
                    stderr=None,
                )

    def live(self) -> bool:
        with self.lock:
            return self.started and (not self.enabled or (self.child is not None and self.child.poll() is None))

    def ready(self) -> bool:
        if not self.enabled or not self.worker_id or not self.live():
            return False
        evidence = read_health_evidence(
            self.evidence_path,
            expected_worker_id=self.worker_id,
            expected_modes=("engineering-worker",),
            max_age_seconds=MAX_EVIDENCE_AGE_SECONDS,
        )
        return evidence.usable and evidence.reported_status in {"healthy", "ready", "ok"}

    def stop(self) -> None:
        with self.lock:
            child = self.child
        if child is None or child.poll() is not None:
            return
        child.terminate()
        try:
            child.wait(timeout=20)
        except subprocess.TimeoutExpired:
            LOG.error("Worker did not stop within grace period; terminating")
            child.kill()
            child.wait(timeout=5)


class Handler(BaseHTTPRequestHandler):
    supervisor: Supervisor

    def _respond(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health/live":
            if self.supervisor.live():
                self._respond(200, {"status": "alive"})
            else:
                self._respond(503, {"status": "unavailable"})
            return
        if self.path == "/health/ready":
            if self.supervisor.ready():
                self._respond(200, {"status": "ready"})
            else:
                # Deliberately generic: no tenant, workspace, job, DB or
                # exception details are exposed to public uptime monitors.
                self._respond(503, {"status": "not_ready"})
            return
        self._respond(404, {"status": "not_found"})

    def log_message(self, fmt: str, *args: Any) -> None:
        # Avoid logging request paths or arbitrary client-supplied content.
        LOG.info("Health endpoint request handled")


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    supervisor = Supervisor()
    supervisor.start()
    handler = type("WorkerHealthHandler", (Handler,), {"supervisor": supervisor})
    server = ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "10000"))), handler)
    server.daemon_threads = True

    def shutdown(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        supervisor.stop()


if __name__ == "__main__":
    main()
