"""Personal Gmail actions registered with KDO's Action Kernel.

Automatic Trash is a reversible, owner-delegated low-risk action. The handler
rechecks the account's persisted cleanup policy and the pending audit record;
OAuth tokens never enter Action Kernel parameters or durable intent payloads.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from services.gmail_client import GmailClient, GmailClientError


MODIFY_SCOPE = "https://www.googleapis.com/auth/gmail.modify"


def register_personal_gmail_actions(kernel: Any, *, store: Any, gmail: GmailClient) -> tuple[str, ...]:
    from services.action_kernel import ActionContract

    async def _access_token(
        owner_id: str, account_id: str, *, require_cleanup: bool, expected_workspace_id: str
    ) -> tuple[dict[str, Any], str]:
        account = store.get_account(owner_id, account_id)
        if not account or account.get("status") != "connected":
            raise RuntimeError("personal_gmail_account_not_connected")
        if not expected_workspace_id or str(account.get("workspace_id") or "") != expected_workspace_id:
            raise RuntimeError("personal_gmail_account_workspace_mismatch")
        scopes = set(account.get("scopes") or [])
        if MODIFY_SCOPE not in scopes:
            raise RuntimeError("gmail_modify_scope_required")
        if require_cleanup and account.get("auto_cleanup_enabled") is not True:
            raise RuntimeError("personal_gmail_cleanup_policy_disabled")

        access_token = store.vault.decrypt(str(account.get("access_token_ciphertext") or ""))
        refresh_token = store.vault.decrypt(str(account.get("refresh_token_ciphertext") or ""))
        if not access_token or not refresh_token:
            raise RuntimeError("personal_gmail_reauthentication_required")
        try:
            expires_at = datetime.fromisoformat(
                str(account.get("token_expires_at")).replace("Z", "+00:00")
            )
        except (TypeError, ValueError):
            expires_at = datetime.min.replace(tzinfo=timezone.utc)
        if expires_at <= datetime.now(timezone.utc) + timedelta(seconds=90):
            refreshed = await gmail.refresh_access_token(refresh_token)
            access_token = str(refreshed["access_token"])
            expires_at = datetime.now(timezone.utc) + timedelta(
                seconds=max(60, int(refreshed.get("expires_in") or 3600))
            )
            store.update_tokens(
                owner_id, account_id,
                access_token_ciphertext=store.vault.encrypt(access_token),
                token_expires_at=expires_at.isoformat(),
            )
        return account, access_token

    async def trash_message(parameters: dict[str, Any], _intent: Any) -> dict[str, Any]:
        owner_id = str(parameters.get("owner_id") or "")
        account_id = str(parameters.get("account_id") or "")
        message_id = str(parameters.get("message_id") or "")
        if not owner_id or not account_id or not message_id:
            raise RuntimeError("personal_gmail_trash_parameters_invalid")
        workspace_id = str(getattr(_intent, "workspace_id", "") or "")
        manual_authorized = parameters.get("manual_authorized") is True
        _, access_token = await _access_token(
            owner_id, account_id, require_cleanup=not manual_authorized,
            expected_workspace_id=workspace_id,
        )
        audit = store.get_cleanup_action(owner_id, account_id, message_id)
        if not audit or audit.get("status") != "pending" or str(audit.get("workspace_id") or "") != workspace_id:
            raise RuntimeError("personal_gmail_cleanup_audit_not_pending")
        result = await gmail.trash_message(access_token, message_id)
        if str(result.get("id") or "") != message_id:
            return {"status": "uncertain", "ok": False, "outcome": "uncertain", "error": "gmail_trash_receipt_mismatch"}
        return {
            "status": "succeeded", "ok": True, "outcome": "succeeded",
            "object_id": message_id, "provider_object_id": message_id,
        }

    async def restore_message(parameters: dict[str, Any], _intent: Any) -> dict[str, Any]:
        owner_id = str(parameters.get("owner_id") or "")
        account_id = str(parameters.get("account_id") or "")
        message_id = str(parameters.get("message_id") or "")
        if not owner_id or not account_id or not message_id:
            raise RuntimeError("personal_gmail_restore_parameters_invalid")
        workspace_id = str(getattr(_intent, "workspace_id", "") or "")
        _, access_token = await _access_token(
            owner_id, account_id, require_cleanup=False,
            expected_workspace_id=workspace_id,
        )
        audit = store.get_cleanup_action(owner_id, account_id, message_id)
        if not audit or audit.get("status") != "trashed" or str(audit.get("workspace_id") or "") != workspace_id:
            raise RuntimeError("personal_gmail_restore_not_available")
        result = await gmail.untrash_message(access_token, message_id)
        if str(result.get("id") or "") != message_id:
            return {"status": "uncertain", "ok": False, "outcome": "uncertain", "error": "gmail_restore_receipt_mismatch"}
        return {
            "status": "succeeded", "ok": True, "outcome": "succeeded",
            "object_id": message_id, "provider_object_id": message_id,
        }

    kernel.register(ActionContract(
        "personal_gmail.trash_message",
        risk_level="low",
        required_parameters=("owner_id", "account_id", "message_id"),
        requires_approval=False,
        irreversible=False,
        autonomous_retryable=False,
        handler=trash_message,
    ))
    kernel.register(ActionContract(
        "personal_gmail.restore_message",
        risk_level="low",
        required_parameters=("owner_id", "account_id", "message_id"),
        requires_approval=False,
        irreversible=False,
        autonomous_retryable=False,
        handler=restore_message,
    ))
    return ("personal_gmail.trash_message", "personal_gmail.restore_message")
