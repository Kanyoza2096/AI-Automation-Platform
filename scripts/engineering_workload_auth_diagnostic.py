"""One-shot production workload-authentication diagnostic.

This command exercises only the registered Engineering Worker DPoP exchange.
It does not construct the worker host, connect to Postgres, inspect the job
queue, start a worker, or execute a build. Run manually in the dedicated
worker service shell; never enable the queue consumer for this check.
"""
from __future__ import annotations

import json
import os
import sys

from services.kdo_engineering_workload_identity_client import (
    EngineeringWorkerWorkloadClient,
    EngineeringWorkloadAuthenticationError,
)


def _required(name: str) -> str:
    value = str(os.environ.get(name, "") or "").strip()
    if not value:
        raise ValueError("required_setting_missing:" + name)
    return value


def run() -> int:
    if os.environ.get("KDO_ENGINEERING_WORKLOAD_AUTH_DIAGNOSTIC", "").strip().lower() != "true":
        print(json.dumps({"status": "blocked", "reason": "explicit_diagnostic_opt_in_required"}))
        return 2

    try:
        origin = _required("KDO_DIRECTOR_WORKLOAD_PUBLIC_ORIGIN")
        workspace_id = _required("KDO_ENGINEERING_WORKSPACE_ID")
        agent_id = _required("KDO_ENGINEERING_AGENT_ID")
        worker_id = _required("KDO_ENGINEERING_WORKER_ID")
        private_key = _required("KDO_ENGINEERING_WORKLOAD_PRIVATE_KEY_B64")
        if not agent_id.startswith("kdo-engineering-worker-"):
            raise ValueError("registered_engineering_agent_id_required")
        if not worker_id.startswith("kdo-engineering-worker-"):
            raise ValueError("registered_engineering_worker_id_required")
        client = EngineeringWorkerWorkloadClient(
            origin=origin,
            workspace_id=workspace_id,
            agent_id=agent_id,
            worker_id=worker_id,
            private_key_b64=private_key,
            timeout_seconds=8.0,
        )
        authorized = client.authorize(
            actor_id=agent_id,
            action="execute_build",
            tenant_id=workspace_id,
            workspace_id=workspace_id,
        )
        if not authorized:
            print(json.dumps({
                "status": "failed",
                "stage": "resource_authorization",
                "reason": "workload_authorization_not_granted",
                "queue_polled": False,
                "job_executed": False,
            }))
            return 1
        print(json.dumps({
            "status": "passed",
            "stage": "nonce_token_dpop_resource_authorization",
            "capability": "engineering:execute_build",
            "queue_polled": False,
            "job_executed": False,
        }))
        return 0
    except (ValueError, EngineeringWorkloadAuthenticationError) as exc:
        # Error identifiers are intentionally sanitized; never print secrets,
        # access tokens, proofs, endpoint response bodies, or key material.
        # Preserve only a short, allowlisted diagnostic identifier. This
        # includes the route and HTTP status or low-level network error class,
        # never the hostname, response body, request data, or credentials.
        raw_reason = str(exc)
        parts = raw_reason.split(":")
        safe_parts = [part for part in parts[:4] if part and (
            part in {
                "workload_endpoint_rejected",
                "workload_endpoint_unavailable",
                "workload_https_origin_required",
                "registered_worker_identity_required",
                "engineering_workload_private_key_invalid",
                "untrusted_workload_token_endpoint",
                "invalid_workload_token_response",
                "workload_token_registry_mismatch",
                "workload_token_scope_not_supported",
                "workload_token_scope_not_granted",
                "workload_route_not_allowed",
                "workload_token_rejected",
                "workload_token_or_dpop_proof_rejected",
                "dpop_proof_required",
            }
            or part.startswith("/director/workload/")
            or part.isdigit()
            or part.startswith("errno_")
            or part.endswith("Error")
        )]
        reason = ":".join(safe_parts) or type(exc).__name__
        print(json.dumps({
            "status": "failed",
            "stage": "configuration_or_workload_authentication",
            "reason": reason,
            "queue_polled": False,
            "job_executed": False,
        }))
        return 1
    except Exception as exc:
        print(json.dumps({
            "status": "failed",
            "stage": "unexpected",
            "reason": type(exc).__name__,
            "queue_polled": False,
            "job_executed": False,
        }))
        return 1


if __name__ == "__main__":
    raise SystemExit(run())
