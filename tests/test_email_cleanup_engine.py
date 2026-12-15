from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone

import pytest

from services.email_triage_engine import EmailTriageEngine, parse_classification
from services.gmail_client import GmailClient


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
    def __init__(self):
        self.client = object()
        self.vault = FakeVault()
        self.rows = {}
        self.page_token = None
        self.account = {
            "id": ACCOUNT,
            "owner_id": OWNER,
            "workspace_id": WORKSPACE,
            "status": "connected",
            "auto_cleanup_enabled": True,
            "scopes": [MODIFY_SCOPE],
            "access_token_ciphertext": "access",
            "refresh_token_ciphertext": "refresh",
            "token_expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
            "cleanup_min_age_days": 30,
            "cleanup_page_token": None,
        }

    def get_account(self, owner_id, account_id):
        assert owner_id == OWNER and account_id == ACCOUNT
        return dict(self.account, cleanup_page_token=self.page_token)

    def get_cleanup_action(self, owner_id, account_id, message_id):
        return self.rows.get(message_id)

    def save_cleanup_action(self, row):
        self.rows[row["gmail_message_id"]] = dict(row)

    def update_cleanup_action_status(self, owner_id, account_id, message_id, *, status, action_intent_id=None):
        self.rows[message_id]["status"] = status
        if action_intent_id:
            self.rows[message_id]["action_intent_id"] = action_intent_id

    def set_cleanup_page_token(self, owner_id, account_id, page_token):
        self.page_token = page_token
        self.account["cleanup_page_token"] = page_token

    def touch_cleanup_account(self, owner_id, account_id):
        return None


class FakeGmail:
    parse_message = staticmethod(GmailClient.parse_message)

    def __init__(self):
        self.calls = []
        self.messages = {}
        for message_id in ("message-1", "message-2"):
            text = ("Weekly promotional offer. " * 12) + "Unsubscribe"
            body = base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")
            self.messages[message_id] = {
                "id": message_id,
                "threadId": "thread-" + message_id,
                "labelIds": ["INBOX", "CATEGORY_PROMOTIONS"],
                "internalDate": str(int((datetime.now(timezone.utc) - timedelta(days=45)).timestamp() * 1000)),
                "payload": {
                    "mimeType": "text/plain",
                    "headers": [
                        {"name": "From", "value": "offers@example.test"},
                        {"name": "Subject", "value": "Weekly promotions"},
                    ],
                    "body": {"data": body},
                },
            }

    async def list_cleanup_candidates(self, access_token, *, max_results, page_token=None):
        self.calls.append(page_token)
        message_id = "message-1" if page_token is None else "message-2"
        return {
            "messages": [{"id": message_id}],
            "next_page_token": "page-2" if page_token is None else None,
        }

    async def get_message(self, access_token, message_id):
        return self.messages[message_id]


class FakeKernel:
    def __init__(self):
        self.contracts = []

    def register(self, contract):
        self.contracts.append(contract)

    async def execute(self, **kwargs):
        return {"status": "succeeded", "intent_id": "intent-" + kwargs["parameters"]["message_id"]}


@pytest.mark.asyncio
async def test_cleanup_progresses_across_gmail_pages_without_reclassifying_prior_messages(monkeypatch):
    import services.action_kernel as action_kernel

    store = FakeStore()
    gmail = FakeGmail()
    kernel = FakeKernel()
    monkeypatch.setattr(
        action_kernel, "build_default_action_kernel",
        lambda *args, **kwargs: kernel,
    )
    engine = EmailTriageEngine(store=store, gmail=gmail)

    first = await engine.cleanup_account(
        owner_id=OWNER, workspace_id=WORKSPACE, account_id=ACCOUNT, max_messages=1
    )
    assert first["trashed"] == 1
    assert store.page_token == "page-2"

    second = await engine.cleanup_account(
        owner_id=OWNER, workspace_id=WORKSPACE, account_id=ACCOUNT, max_messages=1
    )
    assert second["trashed"] == 1
    assert store.page_token is None
    assert gmail.calls == [None, "page-2"]
    assert {row["status"] for row in store.rows.values()} == {"trashed"}
    assert all("body" not in row for row in store.rows.values())


@pytest.mark.asyncio
async def test_cleanup_rejects_account_connected_in_another_workspace():
    store = FakeStore()
    store.account["workspace_id"] = "workspace-other"
    engine = EmailTriageEngine(store=store, gmail=FakeGmail())

    with pytest.raises(Exception, match="email_account_workspace_mismatch"):
        await engine.cleanup_account(
            owner_id=OWNER, workspace_id=WORKSPACE, account_id=ACCOUNT, max_messages=1
        )


def test_cleanup_classification_threshold_accepts_60_percent_but_not_below():
    accepted = parse_classification(
        {"category": "IGNORE", "confidence": 0.60, "reason": "Unwanted promotion"},
        min_confidence=0.60,
    )
    rejected = parse_classification(
        {"category": "IGNORE", "confidence": 0.59, "reason": "Uncertain"},
        min_confidence=0.60,
    )

    assert accepted[0] == "IGNORE"
    assert accepted[1] == 0.60
    assert accepted[3] == "classified"
    assert rejected[0] == "NEEDS_REVIEW"
    assert rejected[3] == "needs_review"
