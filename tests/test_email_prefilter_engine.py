import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from services.email_triage_engine import EmailTriageEngine


class _Vault:
    def decrypt(self, value):
        return "decrypted-token"


class _Store:
    def __init__(self):
        self.vault = _Vault()
        self.saved = []

    def get_account(self, owner_id, account_id):
        return {
            "status": "connected",
            "workspace_id": "workspace-personal",
            "access_token_ciphertext": "encrypted-access",
            "refresh_token_ciphertext": "encrypted-refresh",
            "token_expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        }

    def list_processed_ids(self, account_id, message_ids):
        return set()

    def save_entries(self, rows):
        self.saved.extend(rows)

    def touch_account(self, owner_id, account_id):
        pass


class _Gmail:
    async def list_unread(self, access_token, max_results):
        return [{"id": "message-1"}]

    async def get_message(self, access_token, message_id):
        return {"id": message_id}

    @staticmethod
    def parse_message(message):
        return {
            "message_id": message["id"],
            "thread_id": "",
            "sender": "GitHub <noreply@github.com>",
            "subject": "A notification",
            "body": "An automated update",
        }


class _Gateway:
    def __init__(self):
        self.calls = 0

    def complete_structured(self, *args, **kwargs):
        self.calls += 1
        return SimpleNamespace(
            ok=True,
            data={"category": "FYI", "confidence": 0.99, "reason": "model"},
        )


def test_automated_sender_skips_gateway_call_and_persists_advisory_classification():
    store = _Store()
    gateway = _Gateway()
    engine = EmailTriageEngine(store=store, gmail=_Gmail(), gateway=gateway)

    stats = asyncio.run(engine.process_account(
        owner_id="11111111-1111-4111-8111-111111111111",
        workspace_id="workspace-personal",
        account_id="22222222-2222-4222-8222-222222222222",
    ))

    assert gateway.calls == 0
    assert stats["scanned"] == 1
    assert stats["classified"] == 1
    assert stats["prefiltered"] == 1
    assert stats["llm_calls"] == 0
    assert store.saved[0]["category"] == "FYI"
    assert store.saved[0]["reason"].startswith("deterministic_automated_sender:")


class _ReviewStore:
    def __init__(self, *, classification_status="needs_review", category="NEEDS_REVIEW", workspace_id="workspace-personal"):
        self.vault = _Vault()
        self.entry = {
            "id": "33333333-3333-4333-8333-333333333333",
            "account_id": "22222222-2222-4222-8222-222222222222",
            "gmail_message_id": "gmail-message-1",
            "classification_status": classification_status,
            "category": category,
        }
        self.workspace_id = workspace_id
        self.token_updates = []

    def get_review_entry(self, owner_id, workspace_id, entry_id):
        return self.entry if workspace_id == "workspace-personal" and entry_id == self.entry["id"] else None

    def get_account(self, owner_id, account_id):
        return {
            "status": "connected",
            "workspace_id": self.workspace_id,
            "access_token_ciphertext": "encrypted-access",
            "refresh_token_ciphertext": "encrypted-refresh",
            "token_expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        }

    def update_tokens(self, *args, **kwargs):
        self.token_updates.append((args, kwargs))


class _ReviewGmail:
    def __init__(self):
        self.requested = []

    async def get_message(self, access_token, message_id):
        self.requested.append((access_token, message_id))
        return {"id": message_id}

    @staticmethod
    def parse_message(message, *, max_body_chars):
        return {
            "message_id": message["id"],
            "sender": "Africa's Talking <community@example.com>",
            "subject": "Join us in our next event",
            "date": "Sun, 6 Dec 2026 10:00:00 +0200",
            "body": "You are invited to our upcoming event.",
            "body_truncated": False,
        }


def test_review_message_fetch_is_owner_scoped_and_read_only():
    store = _ReviewStore()
    gmail = _ReviewGmail()
    engine = EmailTriageEngine(store=store, gmail=gmail)

    result = asyncio.run(engine.get_review_message(
        owner_id="11111111-1111-4111-8111-111111111111",
        workspace_id="workspace-personal",
        entry_id="33333333-3333-4333-8333-333333333333",
    ))

    assert result["message"]["subject"] == "Join us in our next event"
    assert result["message"]["body"] == "You are invited to our upcoming event."
    assert gmail.requested == [("decrypted-token", "gmail-message-1")]
    assert store.token_updates == []


def test_review_message_fetch_rejects_entries_not_marked_for_review():
    store = _ReviewStore(classification_status="classified", category="FYI")
    gmail = _ReviewGmail()
    engine = EmailTriageEngine(store=store, gmail=gmail)

    import pytest
    from services.email_triage_engine import EmailTriageError

    with pytest.raises(EmailTriageError, match="email_triage_entry_not_reviewable"):
        asyncio.run(engine.get_review_message(
            owner_id="11111111-1111-4111-8111-111111111111",
            workspace_id="workspace-personal",
            entry_id="33333333-3333-4333-8333-333333333333",
        ))

    assert gmail.requested == []
