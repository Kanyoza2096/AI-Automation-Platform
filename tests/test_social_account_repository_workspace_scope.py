import pytest

from repositories.social_account_repository import SocialAccountRepository


class FakeQuery:
    def __init__(self, client):
        self.client = client

    def select(self, columns):
        self.client.selected = columns
        return self

    def eq(self, column, value):
        self.client.filters.append((column, value))
        return self

    def limit(self, value):
        self.client.limit = value
        return self

    def execute(self):
        return type("Response", (), {"data": self.client.rows})()


class FakeSupabase:
    def __init__(self, rows=None):
        self.rows = list(rows or [])
        self.filters = []
        self.selected = None
        self.limit = None

    def table(self, name):
        assert name == "social_accounts"
        return FakeQuery(self)


def test_social_account_resolution_filters_by_workspace_brand_and_platform():
    client = FakeSupabase()
    repository = SocialAccountRepository(supabase_client=client)

    assert repository.find_by_brand_and_platform(
        "brand-a", "facebook", workspace_id="workspace-a",
    ) is None
    assert client.filters == [
        ("workspace_id", "workspace-a"),
        ("brand_id", "brand-a"),
        ("platform", "facebook"),
    ]
    assert client.limit == 2


@pytest.mark.parametrize("workspace_id", ["", " ", "default", "unbound", "platform"])
def test_social_account_resolution_rejects_missing_or_synthetic_workspace(workspace_id):
    client = FakeSupabase()
    repository = SocialAccountRepository(supabase_client=client)

    with pytest.raises(ValueError, match="workspace_id"):
        repository.find_by_brand_and_platform(
            "brand-a", "facebook", workspace_id=workspace_id,
        )
    assert client.filters == []
