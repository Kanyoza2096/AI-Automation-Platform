"""No-dispatch live probe for Director workload session renewal.

The probe runs the real signed renewal path — ``DirectorWorkloadClient``
through ``DirectorWorkloadSessionManager`` — against the configured Director
workload identity. It never imports the scheduled mission processor, admits a
mission, runs a swarm wave, or calls a dispatch route.

Configuration is read only from the service environment. The probe accepts no
caller-supplied workspace, agent, scope or key material, and the response and
logs never carry tokens, possession proofs, private keys, or raw session
identifiers.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, Mapping

from services.director_workload_identity_client import (
    DirectorWorkloadClient,
    DirectorWorkloadDispatchError,
    DirectorWorkloadSessionManager,
    peek_director_workload_session_manager,
)


logger = logging.getLogger("kanyoza.director.workload_session_probe")

PROBE_ENABLE_ENV = "KDO_DIRECTOR_WORKLOAD_SESSION_PROBE_ENABLED"
PROBE_WORKSPACE_ENV = "KDO_DIRECTOR_WORKLOAD_WORKSPACE_ID"
PROBE_TIMEOUT_ENV = "KDO_DIRECTOR_WORKLOAD_SESSION_PROBE_TIMEOUT_SECONDS"

DEFAULT_TIMEOUT_SECONDS = 10.0
MIN_TIMEOUT_SECONDS = 2.0
MAX_TIMEOUT_SECONDS = 30.0

AUDIT_EVENT = "director_workload_session_renewed"

_WORKSPACE_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_SAFE_CODE_PATTERN = re.compile(r"[a-z][a-z0-9_]{1,79}")


class DirectorWorkloadProbeConfigurationError(RuntimeError):
    """The probe cannot run with the current server-side configuration."""


def probe_enabled() -> bool:
    """Return True only when the operator explicitly opted into the probe."""
    return os.getenv(PROBE_ENABLE_ENV, "").strip().lower() == "true"


def configured_probe_workspace() -> str | None:
    """Return the explicitly configured Director workspace, when one is set."""
    value = os.getenv(PROBE_WORKSPACE_ENV, "").strip()
    return value or None


def _required_setting(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise DirectorWorkloadProbeConfigurationError("probe_setting_missing:" + name)
    return value


def _validated_workspace(value: str) -> str:
    workspace = str(value or "").strip()
    if not _WORKSPACE_PATTERN.fullmatch(workspace):
        raise DirectorWorkloadProbeConfigurationError("probe_workspace_invalid")
    return workspace


def _bounded_timeout(value: float | None) -> float:
    if value is None:
        raw = os.getenv(PROBE_TIMEOUT_ENV, "").strip()
        try:
            value = float(raw) if raw else DEFAULT_TIMEOUT_SECONDS
        except ValueError:
            value = DEFAULT_TIMEOUT_SECONDS
    return max(MIN_TIMEOUT_SECONDS, min(float(value), MAX_TIMEOUT_SECONDS))


def _safe_code(exc: BaseException) -> str:
    """Return only a bounded machine code, never proof/token/body material."""
    text = str(exc).strip()
    match = re.search(r":([a-z][a-z0-9_]{1,79})$", text)
    candidate = match.group(1) if match else text
    return candidate if _SAFE_CODE_PATTERN.fullmatch(candidate) else "unclassified_probe_error"


def _safe_failure_context(exc: BaseException | None) -> str:
    """Expose only the exact renewal route, HTTP status, and allowlisted code."""
    if exc is None:
        return "none"
    text = str(exc).strip()
    match = re.search(
        r"director_workload_http_rejected:(/director/workload/session-renewal(?:-nonce)?):"
        r"([1-5][0-9]{2}):([a-z][a-z0-9_]{1,79})$",
        text,
    )
    if match:
        return f"path={match.group(1)} status={match.group(2)} code={match.group(3)}"
    match = re.search(
        r"director_workload_endpoint_unavailable:(/director/workload/session-renewal(?:-nonce)?):"
        r"([A-Za-z][A-Za-z0-9_]*)$",
        text,
    )
    if match:
        return f"path={match.group(1)} transport_error={match.group(2)}"
    return "unclassified"


def _iso_utc(value: float | None) -> str | None:
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _session_fingerprint(session_id: Any) -> str | None:
    """Return a stable, non-reversible fingerprint instead of a session id."""
    if not isinstance(session_id, str) or not session_id.strip():
        return None
    return hashlib.sha256(session_id.strip().encode("utf-8")).hexdigest()[:16]


def run_director_workload_session_renewal_probe(
    *,
    workspace_id: str,
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Renew through the real client/manager once and report a sanitized result.

    The manager renews only when the session is due. When the manager has no
    observed session expiry yet (a fresh probe client) the probe marks the
    session as due so exactly one real renewal runs and the manager records its
    own schedule and backoff state.
    """
    workspace = _validated_workspace(workspace_id)
    configured_workspace = configured_probe_workspace()
    if configured_workspace is not None and configured_workspace != workspace:
        raise DirectorWorkloadProbeConfigurationError(
            "probe_workspace_not_configured_director_workspace"
        )
    timeout = _bounded_timeout(timeout_seconds)
    environment = os.getenv("KDO_DIRECTOR_WORKLOAD_ENVIRONMENT", "").strip()
    agent_id = _required_setting("KDO_DIRECTOR_WORKLOAD_AGENT_ID")
    try:
        client = DirectorWorkloadClient(
            origin=_required_setting("KDO_DIRECTOR_WORKLOAD_PUBLIC_ORIGIN"),
            workspace_id=workspace,
            agent_id=agent_id,
            private_key_b64=_required_setting("KDO_DIRECTOR_AGENT_PROOF_KEY_B64"),
            transport_origin=os.getenv("KDO_DIRECTOR_WORKLOAD_TRANSPORT_ORIGIN", "").strip(),
            mount_path=os.getenv("KDO_DIRECTOR_WORKLOAD_MOUNT_PATH", "/director"),
            timeout_seconds=timeout,
        )
    except DirectorWorkloadDispatchError as exc:
        raise DirectorWorkloadProbeConfigurationError(
            "probe_director_identity_invalid:" + _safe_code(exc)
        ) from exc

    manager = peek_director_workload_session_manager(
        workspace_id=workspace, client=client
    )
    if manager is None:
        # A dedicated manager keeps the probe from changing the timeout or
        # lifecycle of the dispatch manager used by the mission processor.
        manager = DirectorWorkloadSessionManager(client)

    started = time.monotonic()
    previous_expiry = manager.session_expires_at
    status_before = manager.status()
    if previous_expiry is None:
        # No expiry has ever been observed, so no due decision is possible.
        # Treat the session as due: the manager performs one real renewal and
        # records the resulting expiry, schedule and any failure backoff. The
        # client carries no expiry information to lose in this branch.
        manager.client.session_expires_at = 0.0
    renewal_error: str | None = None
    failure_context = "none"
    try:
        manager.ensure_session()
    except Exception as exc:  # the manager normally fails closed internally
        renewal_error = "renewal_failed:" + _safe_code(exc)
        failure_context = _safe_failure_context(exc)
    status_after = manager.status()
    if failure_context == "none":
        failure_context = str(getattr(manager, "last_failure_context", "none") or "none")
    new_expiry = manager.session_expires_at
    duration_ms = int((time.monotonic() - started) * 1000)

    outcome = renewal_error or str(status_after.get("last_outcome") or "")
    renewal_attempted = (
        outcome != str(status_before.get("last_outcome") or "")
        or status_after.get("last_renewed_at") != status_before.get("last_renewed_at")
    )
    renewal_succeeded = outcome == "renewed" and renewal_attempted
    if renewal_succeeded:
        reason = "session_renewed"
    elif outcome.startswith("renewal_failed:"):
        reason = outcome
    elif previous_expiry is None:
        reason = "session_expiry_unknown"
    else:
        reason = "session_not_due"

    receipt = getattr(manager.client, "last_renewal_receipt", None)
    if not isinstance(receipt, Mapping) or receipt.get("expires_at") != new_expiry:
        # Only trust a receipt that describes the session observed right now.
        receipt = None

    result = {
        "status": (
            "renewed"
            if renewal_succeeded
            else "failed" if reason.startswith("renewal_failed:") else "not_due"
        ),
        "probe": "director_workload_session_renewal",
        "workspace_id": workspace,
        "agent_id": agent_id,
        "environment": environment or None,
        "renewal_attempted": bool(renewal_attempted),
        "renewal_succeeded": bool(renewal_succeeded),
        "reason": reason,
        "previous_expires_at": _iso_utc(previous_expiry),
        "new_expires_at": _iso_utc(new_expiry),
        "session_id_fingerprint": _session_fingerprint(
            receipt.get("session_id") if receipt else None
        ),
        "session_id_returned": False,
        "session_reused": bool(receipt["session_reused"]) if receipt else None,
        "authority_added": False,
        "dispatch_triggered": False,
        "audit": {
            "event": AUDIT_EVENT,
            # The registry inserts this audit row in the same transaction that
            # returns the renewal receipt, so a validated receipt confirms it.
            "confirmed": bool(
                receipt
                and receipt.get("renewal_source") == "director_workload_self_renewal"
            ),
            "basis": "registry_renewal_receipt" if receipt else "not_available",
        },
        "duration_ms": duration_ms,
    }
    log = logger.info if result["status"] != "failed" else logger.warning
    log(
        "director_workload_session_renewal_probe outcome=%s reason=%s workspace_id=%s "
        "agent_id=%s attempted=%s succeeded=%s session_fingerprint=%s "
        "previous_expires_at=%s new_expires_at=%s duration_ms=%s failure_context=%s",
        result["status"],
        reason,
        workspace,
        agent_id,
        result["renewal_attempted"],
        result["renewal_succeeded"],
        result["session_id_fingerprint"],
        result["previous_expires_at"],
        result["new_expires_at"],
        duration_ms,
        failure_context,
    )
    return result


__all__ = [
    "AUDIT_EVENT",
    "DirectorWorkloadProbeConfigurationError",
    "PROBE_ENABLE_ENV",
    "PROBE_TIMEOUT_ENV",
    "PROBE_WORKSPACE_ENV",
    "configured_probe_workspace",
    "probe_enabled",
    "run_director_workload_session_renewal_probe",
]
