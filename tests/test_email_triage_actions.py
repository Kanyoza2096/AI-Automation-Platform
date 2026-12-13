from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from services.email_triage_actions import register_personal_gmail_actions


OWNER = "11111111-1111-4111-8111-111111111111"
ACCOUNT = "22222222-2222-4222-8222-222222222222"
WORKSPACE = "workspace-personal"
MODIFY_SCOPE = "https://www.googleapis.com/auth/gmail.modify"


class FakeVault:
    def decrypt(self, value):
        return value

    def encrypt(self, value):
        return value


class FakeStore:
    def __init__(self, *, enabled=True, audit_status="pending"):
        self.account = {
            "id": ACCOUNT,
            "owner_id": OWNER,
            "workspace_id": WORKSPACE,
            "status": "connected",
            "auto_cleanup_enabled": enabled,
            "scopes": [MODIFY_SCOPE],
            "access_token_ciphertext": "access",
            "refresh_token_ciphertext": "refresh",
            "token_expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        }
        self.audit = {"status": audit_status, "workspace_id": WORKSPACE} if audit_status else None
        self.vault = FakeVault()

    def get_account(self, owner_id, account_id):
        assert owner_id == OWNER
        assert account_id == ACCOUNT
        return dict(self.account)

    def get_cleanup_action(self, owner_id, account_id, message_id):
        assert owner_id == OWNER
        assert account_id == ACCOUNT
        assert message_id == "message-1"
        return dict(self.audit) if self.audit else None

    def update_tokens(self, *args, **kwargs):
        raise AssertionError("unexpected refresh for unexpired token")


class FakeGmail:
    def __init__(self):
        self.trashed = []
        self.untrashed = []

    async def trash_message(self, access_token, message_id):
        self.trashed.append((access_token, message_id))
        return {"id": message_id}

    async def untrash_message(self, access_token, message_id):
        self.untrashed.append((access_token, message_id))
        return {"id": message_id}


class FakeIntent:
    def __init__(self, workspace_id=WORKSPACE):
        self.workspace_id = workspace_id


class FakeKernel:
    def __init__(self):
        self.contracts = {}

    def register(self, contract):
        self.contracts[contract.action_type] = contract


@pytest.mark.asyncio
async def test_trash_action_requires_owner_enabled_policy_and_pending_audit():
    store = FakeStore(enabled=False)
    gmail = FakeGmail()
    kernel = FakeKernel()
    register_personal_gmail_actions(kernel, store=store, gmail=gmail)
    contract = kernel.contracts["personal_gmail.trash_message"]

    with pytest.raises(RuntimeError, match="cleanup_policy_disabled"):
        await contract.handler(
            {"owner_id": OWNER, "account_id": ACCOUNT, "message_id": "message-1"},
            FakeIntent(),
        )
    assert gmail.trashed == []
    assert contract.risk_level == "low"
    assert contract.requires_approval is False
    assert contract.irreversible is False


@pytest.mark.asyncio
async def test_explicit_manual_trash_does_not_require_auto_cleanup_toggle():
    store = FakeStore(enabled=False, audit_status="pending")
    gmail = FakeGmail()
    kernel = FakeKernel()
    register_personal_gmail_actions(kernel, store=store, gmail=gmail)
    contract = kernel.contracts["personal_gmail.trash_message"]

    result = await contract.handler(
        {"owner_id": OWNER, "account_id": ACCOUNT, "message_id": "message-1", "manual_authorized": True},
        FakeIntent(),
    )
    assert result["outcome"] == "succeeded"
    assert gmail.trashed == [("access", "message-1")]

@pytest.mark.asyncio
async def test_trash_action_requires_a_pending_audit_record():
    store = FakeStore(enabled=True, audit_status=None)
    gmail = FakeGmail()
    kernel = FakeKernel()
    register_personal_gmail_actions(kernel, store=store, gmail=gmail)
    contract = kernel.contracts["personal_gmail.trash_message"]

    with pytest.raises(RuntimeError, match="audit_not_pending"):
        await contract.handler(
            {"owner_id": OWNER, "account_id": ACCOUNT, "message_id": "message-1"},
            FakeIntent(),
        )
    assert gmail.trashed == []


@pytest.mark.asyncio
async def test_trash_action_moves_only_preapproved_pending_message_to_trash():
    store = FakeStore(enabled=True, audit_status="pending")
    gmail = FakeGmail()
    kernel = FakeKernel()
    register_personal_gmail_actions(kernel, store=store, gmail=gmail)
    contract = kernel.contracts["personal_gmail.trash_message"]

    result = await contract.handler(
        {"owner_id": OWNER, "account_id": ACCOUNT, "message_id": "message-1"},
        FakeIntent(),
    )
    assert result["outcome"] == "succeeded"
    assert result["object_id"] == "message-1"
    assert gmail.trashed == [("access", "message-1")]


@pytest.mark.asyncio
async def test_restore_action_requires_audited_trashed_message():
    store = FakeStore(enabled=False, audit_status="trashed")
    gmail = FakeGmail()
    kernel = FakeKernel()
    register_personal_gmail_actions(kernel, store=store, gmail=gmail)
    contract = kernel.contracts["personal_gmail.restore_message"]

    result = await contract.handler(
        {"owner_id": OWNER, "account_id": ACCOUNT, "message_id": "message-1"},
        FakeIntent(),
    )
    assert result["outcome"] == "succeeded"
    assert gmail.untrashed == [("access", "message-1")]



@pytest.mark.asyncio
async def test_trash_action_rejects_workspace_mismatch_before_gmail_call():
    store = FakeStore(enabled=True, audit_status="pending")
    gmail = FakeGmail()
    kernel = FakeKernel()
    register_personal_gmail_actions(kernel, store=store, gmail=gmail)
    contract = kernel.contracts["personal_gmail.trash_message"]

    with pytest.raises(RuntimeError, match="workspace_mismatch"):
        await contract.handler(
            {"owner_id": OWNER, "account_id": ACCOUNT, "message_id": "message-1"},
            FakeIntent("workspace-other"),
        )
    assert gmail.trashed == []
