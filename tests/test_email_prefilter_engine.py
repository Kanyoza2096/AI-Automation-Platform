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
