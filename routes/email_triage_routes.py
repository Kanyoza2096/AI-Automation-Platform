"""Authenticated personal Gmail account linking, triage and owner-authorised cleanup."""
from __future__ import annotations

import hashlib
import html
import logging
import secrets
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import HTMLResponse

from core.security.deps import require_auth_context
from core.request_context import RequestContext
from services.email_triage_engine import EmailTriageEngine, EmailTriageError, EmailTriageStore, state_digest
from services.gmail_client import GmailClient, GmailClientError

router = APIRouter(prefix="/api/v1/email-triage", tags=["personal-email-triage"])
# Production logging is configured only for the kanyoza.* namespace.
logger = logging.getLogger("kanyoza.email_triage.routes")


class _OAuthCallbackAccessLogRedaction(logging.Filter):
    """Remove OAuth authorization code/state from Uvicorn access-log arguments."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3:
            request_target = str(args[2])
            if "/api/v1/email-triage/oauth/callback" in request_target:
                safe_args = list(args)
                safe_args[2] = "/api/v1/email-triage/oauth/callback?[REDACTED]"
                record.args = tuple(safe_args)
        return True


_access_logger = logging.getLogger("uvicorn.access")
if not any(isinstance(item, _OAuthCallbackAccessLogRedaction) for item in _access_logger.filters):
    _access_logger.addFilter(_OAuthCallbackAccessLogRedaction())


def _owner_identity(context: RequestContext) -> RequestContext:
    """Accept only a KCPG-signed, authenticated human platform owner."""
    if (
        getattr(context, "principal_type", "") != "human"
        or getattr(context, "auth_method", "") != "supabase_jwt"
        or bool(getattr(context, "species_privileges", False))
        or str(getattr(context, "platform_role", "") or "") != "super_admin"
        or not context.has_permission("platform:control_plane:access")
        or not str(getattr(context, "principal_id", "") or "").strip()
        or not str(getattr(context, "workspace_id", "") or "").strip()
    ):
        raise HTTPException(status_code=403, detail="Personal Email Triage is restricted to the authenticated human owner")
    try:
        from uuid import UUID
        UUID(str(context.principal_id))
    except (TypeError, ValueError):
        raise HTTPException(status_code=403, detail="Owner identity is not a valid user identifier") from None
    return context


def _store() -> EmailTriageStore:
    try:
        return EmailTriageStore()
    except EmailTriageError:
        raise HTTPException(status_code=503, detail="Personal Email Triage storage or credential encryption is unavailable") from None


def _callback_page(message: str, *, success: bool) -> HTMLResponse:
    title = "Gmail account connected" if success else "Gmail account connection failed"
    safe_message = html.escape(message)
    color = "#166534" if success else "#991b1b"
    return HTMLResponse(
        "<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{title}</title></head><body style='font-family:system-ui;max-width:620px;margin:12vh auto;padding:24px'>"
        f"<h2 style='color:{color}'>{title}</h2><p>{safe_message}</p>"
        "<p>Return to KDO Command Center and refresh Personal Email Triage.</p></body></html>",
        status_code=200 if success else 400,
    )


@router.get("/accounts")
async def list_personal_email_accounts(context: RequestContext = Depends(require_auth_context)):
    identity = _owner_identity(context)
    try:
        return {"accounts": _store().list_accounts(str(identity.principal_id), str(identity.workspace_id))}
    except EmailTriageError:
        raise HTTPException(status_code=503, detail="Email account list is unavailable") from None


@router.post("/oauth/start")
async def start_gmail_oauth(context: RequestContext = Depends(require_auth_context)):
    identity = _owner_identity(context)
    store = _store()
    try:
        gmail = GmailClient.from_env()
    except GmailClientError:
        raise HTTPException(status_code=503, detail="Google OAuth is not configured") from None
    try:
        state = secrets.token_urlsafe(32)
        store.create_oauth_state({
            "state_hash": state_digest(state),
            "owner_id": str(identity.principal_id),
            "workspace_id": str(identity.workspace_id),
            "redirect_uri": gmail.redirect_uri,
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
        })
        return {"authorization_url": gmail.authorization_url(state), "expires_in_seconds": 600}
    except EmailTriageError:
        raise HTTPException(status_code=503, detail="OAuth state could not be stored securely") from None
    finally:
        await gmail.aclose()


@router.get("/oauth/callback")
async def gmail_oauth_callback(
    code: str | None = Query(default=None, max_length=4096),
    state: str | None = Query(default=None, max_length=256),
    error: str | None = Query(default=None, max_length=120),
):
    if error:
        return _callback_page("Google did not complete the account authorisation.", success=False)
    if not code or not state:
        return _callback_page("The authorisation response was incomplete. Start account linking again in KDO.", success=False)

    store = _store()
    try:
        state_row = store.consume_oauth_state(state_digest(state))
    except (EmailTriageError, ValueError):
        return _callback_page("The authorisation state could not be verified. Start account linking again.", success=False)
    if not state_row:
        return _callback_page("The authorisation request expired or was already used. Start again in KDO.", success=False)

    try:
        gmail = GmailClient.from_env()
    except GmailClientError:
        return _callback_page("Google OAuth configuration is unavailable on the KDO backend.", success=False)

    try:
        if str(state_row.get("redirect_uri") or "") != gmail.redirect_uri:
            return _callback_page("The registered callback URI changed during authorisation. Start again.", success=False)
        tokens = await gmail.exchange_code(code)
        scope_set = set(str(tokens.get("scope") or "").split())
        allowed_scopes = set(GmailClient.SCOPES) | {"https://www.googleapis.com/auth/userinfo.email"}
        if "https://www.googleapis.com/auth/gmail.modify" not in scope_set or not scope_set.issubset(allowed_scopes):
            return _callback_page("Google did not grant the requested Gmail read and reversible-cleanup permissions.", success=False)
        profile = await gmail.user_info(str(tokens["access_token"]))
        owner_id = str(state_row.get("owner_id") or "")
        google_subject = str(profile["sub"])
        existing = store.find_account_by_google_subject(owner_id, google_subject)
        refresh_token = str(tokens.get("refresh_token") or "")
        if not refresh_token and existing:
            existing_scopes = set(existing.get("scopes") or [])
            if "https://www.googleapis.com/auth/gmail.modify" in existing_scopes:
                refresh_token = store.vault.decrypt(str(existing.get("refresh_token_ciphertext") or ""))
        if not refresh_token:
            return _callback_page("Google did not issue a refresh token. Reconnect and approve offline access.", success=False)
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=max(60, int(tokens.get("expires_in") or 3600)))
        store.save_account({
            "id": str(existing.get("id")) if existing else str(uuid4()),
            "owner_id": owner_id,
            "workspace_id": str(state_row.get("workspace_id") or ""),
            "google_subject": google_subject,
            "email": str(profile["email"]).strip().lower(),
            "display_name": str(profile.get("name") or profile["email"])[:160],
            "access_token_ciphertext": store.vault.encrypt(str(tokens["access_token"])),
            "refresh_token_ciphertext": store.vault.encrypt(refresh_token),
            "token_expires_at": expires_at.isoformat(),
            "scopes": sorted(scope_set),
            "status": "connected",
            "updated_at": datetime.now(timezone.utc).isoformat(),
        })
        return _callback_page(f"{profile['email']} is now connected to KDO.", success=True)
    except (GmailClientError, EmailTriageError, KeyError, TypeError, ValueError):
        return _callback_page("KDO could not securely complete this Gmail connection. Check configuration and try again.", success=False)
    finally:
        await gmail.aclose()


@router.post("/accounts/{account_id}/cleanup-policy")
async def set_auto_cleanup_policy(
    account_id: str,
    enabled: bool = Query(...),
    context: RequestContext = Depends(require_auth_context),
):
    identity = _owner_identity(context)
    store = _store()
    account = store.get_account(str(identity.principal_id), account_id)
    if not account or str(account.get("workspace_id") or "") != str(identity.workspace_id):
        raise HTTPException(status_code=404, detail="Email account not found")
    modify_scope = "https://www.googleapis.com/auth/gmail.modify"
    if enabled and modify_scope not in set(account.get("scopes") or []):
        raise HTTPException(
            status_code=409,
            detail="Reconnect this Gmail account and approve the requested cleanup permission before enabling automatic cleanup",
        )
    try:
        store.set_cleanup_enabled(str(identity.principal_id), str(identity.workspace_id), account_id, enabled)
        return {
            "ok": True,
            "account_id": account_id,
            "auto_cleanup_enabled": enabled,
            "minimum_age_days": int(account.get("cleanup_min_age_days") or 30),
            "action": "move_to_trash",
        }
    except EmailTriageError:
        raise HTTPException(status_code=503, detail="Cleanup policy could not be saved") from None


@router.get("/cleanup-history")
async def list_cleanup_history(
    account_id: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=50, ge=1, le=100),
    context: RequestContext = Depends(require_auth_context),
):
    identity = _owner_identity(context)
    try:
        return {
            "actions": _store().list_cleanup_actions(
                str(identity.principal_id), workspace_id=str(identity.workspace_id), account_id=account_id, limit=limit
            )
        }
    except EmailTriageError:
        raise HTTPException(status_code=503, detail="Cleanup history is unavailable") from None


@router.post("/accounts/{account_id}/manual-empty-inbox")
async def manual_empty_personal_inbox(
    account_id: str,
    page_token: str | None = Query(default=None, max_length=4096),
    context: RequestContext = Depends(require_auth_context),
):
    """Owner-triggered full-Inbox move to Trash; deliberately bypasses classification."""
    identity = _owner_identity(context)
    try:
        engine = EmailTriageEngine()
    except (EmailTriageError, GmailClientError):
        raise HTTPException(status_code=503, detail="Personal Email Triage is not configured") from None
    try:
        result = await engine.manual_empty_inbox(
            owner_id=str(identity.principal_id),
            workspace_id=str(identity.workspace_id),
            account_id=account_id,
            page_token=page_token,
            max_messages=100,
        )
        return {"ok": True, "account_id": account_id, "mode": "manual_no_classifier", "stats": result}
    except EmailTriageError as exc:
        code = str(exc)
        status_code = 404 if code in {"email_account_not_found", "email_account_workspace_mismatch"} else 409 if code in {
            "email_account_not_connected", "email_account_requires_cleanup_scope", "email_account_requires_reauthentication"
        } else 503
        raise HTTPException(status_code=status_code, detail=code) from None
    except GmailClientError:
        raise HTTPException(status_code=503, detail="Gmail could not complete the manual Inbox operation") from None
    finally:
        await engine.aclose()


@router.post("/accounts/{account_id}/cleanup/{message_id}/restore")
async def restore_trashed_email(
    account_id: str,
    message_id: str,
    context: RequestContext = Depends(require_auth_context),
):
    identity = _owner_identity(context)
    try:
        engine = EmailTriageEngine()
    except (EmailTriageError, GmailClientError):
        raise HTTPException(status_code=503, detail="Personal Email Triage is not configured") from None
    try:
        result = await engine.restore_cleanup_message(
            owner_id=str(identity.principal_id),
            workspace_id=str(identity.workspace_id),
            account_id=account_id,
            message_id=message_id,
        )
        if result.get("status") == "restored":
            return result
        status_code = 409 if result.get("status") == "reconciliation_required" else 503
        raise HTTPException(status_code=status_code, detail="Gmail restore did not complete with a confirmed receipt")
    except EmailTriageError as exc:
        status_code = 404 if str(exc) in {"email_account_not_found", "email_account_workspace_mismatch", "email_cleanup_restore_not_available"} else 409 if str(exc) == "email_account_not_connected" else 503
        raise HTTPException(status_code=status_code, detail=str(exc)) from None
    except GmailClientError:
        raise HTTPException(status_code=503, detail="Gmail could not restore this message") from None
    finally:
        await engine.aclose()


@router.get("/entries")
async def list_triage_entries(
    account_id: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=50, ge=1, le=100),
    context: RequestContext = Depends(require_auth_context),
):
    identity = _owner_identity(context)
    try:
        return {"entries": _store().list_entries(str(identity.principal_id), workspace_id=str(identity.workspace_id), account_id=account_id, limit=limit)}
    except EmailTriageError:
        raise HTTPException(status_code=503, detail="Email triage history is unavailable") from None


@router.get("/entries/{entry_id}/message")
async def get_triage_review_message(
    entry_id: str,
    context: RequestContext = Depends(require_auth_context),
):
    """Fetch a NEEDS_REVIEW message body live from Gmail without changing the mailbox."""
    identity = _owner_identity(context)
    try:
        engine = EmailTriageEngine()
    except (EmailTriageError, GmailClientError):
        raise HTTPException(status_code=503, detail="Personal Email Triage is not configured") from None
    try:
        return await engine.get_review_message(
            owner_id=str(identity.principal_id),
            workspace_id=str(identity.workspace_id),
            entry_id=entry_id,
        )
    except EmailTriageError as exc:
        code = str(exc)
        status_code = 404 if code in {
            "email_triage_entry_not_found",
            "email_account_not_found",
            "email_account_workspace_mismatch",
        } else 409 if code in {
            "email_triage_entry_not_reviewable",
            "email_account_not_connected",
            "email_account_requires_reauthentication",
        } else 503
        raise HTTPException(status_code=status_code, detail=code) from None
    except GmailClientError:
        raise HTTPException(status_code=503, detail="Gmail could not load this message. No mailbox changes were made.") from None
    finally:
        await engine.aclose()


@router.post("/accounts/{account_id}/triage")
async def run_manual_triage(account_id: str, context: RequestContext = Depends(require_auth_context)):
    identity = _owner_identity(context)
    run_id = uuid4().hex[:12]
    account_ref = hashlib.sha256(account_id.encode("utf-8")).hexdigest()[:12]
    try:
        engine = EmailTriageEngine()
    except (EmailTriageError, GmailClientError) as exc:
        logger.error(
            "personal_gmail_triage_engine_init_failed",
            extra={
                "email_triage_run_id": run_id,
                "email_triage_account_ref": account_ref,
                "email_triage_error_code": str(exc)[:64],
                "email_triage_error_type": type(exc).__name__,
            },
        )
        raise HTTPException(status_code=503, detail="Email Triage is not configured") from None
    try:
        result = await engine.process_account(
            owner_id=str(identity.principal_id),
            workspace_id=str(identity.workspace_id),
            account_id=account_id,
        )
        logger.info(
            "personal_gmail_triage_completed",
            extra={
                "email_triage_run_id": run_id,
                "email_triage_account_ref": account_ref,
                "email_triage_scanned": int(result.get("scanned", 0)),
                "email_triage_classified": int(result.get("classified", 0)),
            },
        )
        return {
            "ok": True, "account_id": account_id, "mode": "read_only_manual",
            "stats": result, "diagnostic_id": run_id,
        }
    except EmailTriageError as exc:
        logger.warning(
            "personal_gmail_triage_failed",
            extra={
                "email_triage_run_id": run_id,
                "email_triage_account_ref": account_ref,
                "email_triage_error_code": str(exc)[:64],
                "email_triage_error_type": type(exc).__name__,
            },
        )
        status_code = 404 if str(exc) in {"email_account_not_found", "email_account_workspace_mismatch"} else 409 if str(exc) in {
            "email_account_not_connected", "email_account_requires_reauthentication"
        } else 503
        raise HTTPException(status_code=status_code, detail=str(exc)) from None
    except GmailClientError as exc:
        logger.warning(
            "personal_gmail_triage_failed",
            extra={
                "email_triage_run_id": run_id,
                "email_triage_account_ref": account_ref,
                "email_triage_error_code": str(exc)[:64],
                "email_triage_error_type": type(exc).__name__,
            },
        )
        raise HTTPException(status_code=503, detail="Gmail could not be read. No mailbox changes were made.") from None
    except Exception as exc:
        logger.error(
            "personal_gmail_triage_unexpected_failure",
            extra={
                "email_triage_run_id": run_id,
                "email_triage_account_ref": account_ref,
                "email_triage_error_type": type(exc).__name__,
            },
        )
        raise HTTPException(
            status_code=503,
            detail=f"Read-only email triage failed unexpectedly. No mailbox changes were made. Diagnostic ID: {run_id}",
        ) from None
    finally:
        await engine.aclose()


__all__ = ["router", "_owner_identity"]
