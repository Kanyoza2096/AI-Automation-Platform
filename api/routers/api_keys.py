from fastapi import APIRouter, Depends, Request, HTTPException
from pydantic import BaseModel, Field
from typing import Optional
from datetime import datetime, timedelta, timezone
import logging

from api.dependencies import *
from api.v1_models import *
from api.v1_helpers import *
from api.v1_stores import *

from core.plugin_execution import resolve_plugin_workspace

from config.settings import settings
from core.security.deps import require_human_workspace_admin

logger = logging.getLogger(__name__)

router = APIRouter()


class EngineeringWorkerTokenGenerateRequest(BaseModel):
    tenant_id: str = Field(..., min_length=1, max_length=128)
    expires_in_days: int = Field(default=90, ge=1, le=365)


# ═══════════════════════════════════════════════════════════════════════════
# API KEYS — A02/A07
# ═══════════════════════════════════════════════════════════════════════════

@router.post("/keys/generate")
async def generate_api_key(
    body: APIKeyGenerateRequest,
    audit_log: AsyncAuditLog = Depends(get_audit_log),
    _auth: bool = Depends(require_auth),
    _admin=Depends(require_workspace_admin),
    _rate=create_rate_limit_dependency("key_generation", max_per_minute=settings.api_rate_limit_key_generation_per_user),
):
    """Generate a durable, workspace-scoped API token.

    Tokens are managed by APITokenManager and are never stored in the legacy
    global ``api_keys`` store. The plaintext token is returned only once.
    """
    try:
        workspace_id = resolve_plugin_workspace()
        from core.api_tokens import api_token_manager
        expires_at = (
            (datetime.now(timezone.utc) + timedelta(days=body.expires_in_days)).isoformat()
            if body.expires_in_days is not None else None
        )
        result = await _async_wrap(
            api_token_manager.create_token,
            workspace_id,
            body.label,
            body.scopes,
            expires_at,
        )
        await append_audit(
            audit_log, "api_key_created", f"key:{result['id']}", status_str="success",
        )
        return _ok({
            "key_id": result["id"],
            "token": result["token"],
            "label": result["name"],
            "permissions": result["permissions"],
            "scopes": result["permissions"],
            "expires_at": expires_at,
            "note": "Store this token securely. It will not be shown again.",
        }, 201)
    except RuntimeError as exc:
        return _err(str(exc), 503)
    except Exception as exc:
        return _safe_err(exc, "POST /api/v1/keys/generate")


@router.post("/keys/engineering-worker")
async def generate_engineering_worker_token(
    body: EngineeringWorkerTokenGenerateRequest,
    audit_log: AsyncAuditLog = Depends(get_audit_log),
    ctx=Depends(require_human_workspace_admin),
    _rate=create_rate_limit_dependency("key_generation", max_per_minute=settings.api_rate_limit_key_generation_per_user),
):
    """Issue a one-time, write-only credential restricted to execute_build."""
    workspace_id = str(getattr(ctx, "workspace_id", "") or "").strip()
    tenant_id = body.tenant_id.strip()
    if not workspace_id or not tenant_id:
        return _err("A human workspace administrator and explicit tenant scope are required", 400)
    expires_at = (datetime.now(timezone.utc) + timedelta(days=body.expires_in_days)).isoformat()
    try:
        from core.api_tokens import api_token_manager
        result = await _async_wrap(
            api_token_manager.create_engineering_worker_token,
            workspace_id,
            tenant_id,
            expires_at=expires_at,
        )
        try:
            await append_audit(
                audit_log,
                "engineering_worker_credential_issued",
                f"key:{result['id']}",
                status_str="success",
            )
        except Exception:
            revoked = await _async_wrap(
                api_token_manager.revoke_token, result["id"], workspace_id
            )
            logger.exception(
                "Engineering worker credential audit failed; issuance was revoked "
                "workspace=%s key_id=%s revoked=%s",
                workspace_id, result["id"], bool(revoked),
            )
            return _err("Credential issuance was not completed because its audit record could not be stored", 503)
        return _ok({
            "key_id": result["id"],
            "token": result["token"],
            "workspace_id": workspace_id,
            "tenant_id": tenant_id,
            "credential_purpose": result["credential_purpose"],
            "permissions": result["permissions"],
            "resource_constraints": result["resource_constraints"],
            "expires_at": expires_at,
            "note": "Store this credential in the worker secret manager. It is shown only once.",
        }, 201)
    except ValueError as exc:
        return _err(str(exc), 400)
    except RuntimeError as exc:
        logger.error("Engineering worker credential persistence failed: %s", type(exc).__name__)
        return _err("Engineering worker credential could not be durably stored", 503)
    except Exception as exc:
        return _safe_err(exc, "POST /api/v1/keys/engineering-worker")


@router.get("/keys")
async def list_api_keys(
    _auth: bool = Depends(require_auth),
    _admin=Depends(require_workspace_admin),
):
    """List active API tokens for the trusted workspace only."""
    try:
        workspace_id = resolve_plugin_workspace()
        from core.api_tokens import api_token_manager
        keys = await _async_wrap(api_token_manager.list_tokens, workspace_id)
        return _ok({"keys": keys, "count": len(keys), "workspace_id": workspace_id})
    except Exception as exc:
        return _safe_err(exc, "GET /api/v1/keys")


@router.delete("/keys/{key_id}")
async def revoke_api_key(
    key_id: str,
    audit_log: AsyncAuditLog = Depends(get_audit_log),
    _auth: bool = Depends(require_auth),
    _admin=Depends(require_human_workspace_admin),
):
    """Revoke a workspace-scoped API token."""
    try:
        workspace_id = resolve_plugin_workspace()
        from core.api_tokens import api_token_manager
        revoked = await _async_wrap(api_token_manager.revoke_token, key_id, workspace_id)
        if not revoked:
            return _err("API key not found", 404)
        await append_audit(
            audit_log, "api_key_revoked", f"key:{key_id}", status_str="success",
        )
        return _ok({"revoked": True, "key_id": key_id})
    except Exception as exc:
        return _safe_err(exc, f"DELETE /api/v1/keys/{key_id}")
