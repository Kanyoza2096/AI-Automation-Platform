"""V71.13 production runtime convergence observability surface."""
from __future__ import annotations
from fastapi import APIRouter, Depends, HTTPException, Request

router = APIRouter(prefix="/api/v1/runtime", tags=["runtime-convergence"])


def _auth():
    from api.v1 import require_auth
    return require_auth


def _gateway_human_auth():
    # Validate the KCPG service credential and bind its signed human envelope.
    from core.security.deps import require_auth_context
    return require_auth_context


@router.get("/convergence", dependencies=[Depends(_auth())])
async def convergence_status(request: Request):
    runtime = getattr(request.app.state, "production_runtime", None)
    if runtime is None:
        raise HTTPException(503, detail="production runtime convergence is not initialized")
    return runtime.status()


@router.get("/convergence/workspace/{workspace_id}", dependencies=[Depends(_auth())])
async def workspace_convergence_status(workspace_id: str, request: Request):
    runtime = getattr(request.app.state, "production_runtime", None)
    if runtime is None:
        raise HTTPException(503, detail="production runtime convergence is not initialized")
    identity = getattr(request.state, "auth_identity", None)
    claimed = getattr(identity, "workspace_id", None)
    if claimed and str(claimed) != str(workspace_id):
        raise HTTPException(403, detail="workspace mismatch")
    runtime.workspace_runtime(workspace_id)
    return {"workspace_id": workspace_id, "composed": True, "canonical_execution": True}


@router.get(
    "/convergence/workspace/{workspace_id}/registry-read-check",
    dependencies=[Depends(_gateway_human_auth())],
)
async def workspace_registry_read_check(workspace_id: str, request: Request):
    """Read-only proof that the restricted registry login can read this workspace."""
    runtime = getattr(request.app.state, "production_runtime", None)
    if runtime is None:
        raise HTTPException(503, detail="production runtime convergence is not initialized")

    # require_auth validates the service credential and, when present, the
    # Gateway HMAC envelope. Only that verified RequestContext may establish
    # the human workspace identity for this diagnostic.
    identity = getattr(request.state, "request_context", None)
    claimed = getattr(identity, "workspace_id", None)
    principal_type = getattr(identity, "principal_type", None)
    if not identity or principal_type != "human" or not claimed:
        raise HTTPException(403, detail="authenticated workspace identity is required")
    if str(claimed) != str(workspace_id):
        raise HTTPException(403, detail="workspace mismatch")

    try:
        workspace_runtime = runtime.workspace_runtime(workspace_id)
        repository = workspace_runtime.get("agent_registry_store")
        if repository is None:
            raise HTTPException(503, detail="restricted agent registry is not configured")

        # These repository methods open their own restricted-role transactions,
        # verify the login posture, set app.workspace_id transaction-locally,
        # and SELECT with an explicit workspace predicate. No writes occur.
        identities = repository.list_identities(workspace_id)
        permissions = repository.list_permissions(workspace_id)
    except HTTPException:
        raise
    except Exception as exc:
        from services.v71_19_agent_registry_postgres_repository import (
            RegistryPersistenceUnavailable,
        )
        if isinstance(exc, RegistryPersistenceUnavailable):
            raise HTTPException(503, detail="restricted agent registry read failed") from exc
        raise HTTPException(503, detail="restricted agent registry read is unavailable") from exc

    return {
        "workspace_id": workspace_id,
        "read_only": True,
        "authority": "none",
        "restricted_role": "verified",
        "workspace_scoped_reads": "passed",
        "identity_rows": len(identities),
        "permission_rows": len(permissions),
    }
