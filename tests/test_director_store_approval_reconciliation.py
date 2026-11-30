import pytest

from services.director.stores import InMemoryStore


@pytest.mark.asyncio
async def test_in_memory_store_lists_only_approved_workspace_tasks():
    store = InMemoryStore()
    store.tasks = {
        "approved": {
            "id": "approved",
            "scope_type": "workspace",
            "workspace_id": "workspace-a",
            "status": "approved",
        },
        "pending": {
            "id": "pending",
            "scope_type": "workspace",
            "workspace_id": "workspace-a",
            "status": "approval_required",
        },
        "other-workspace": {
            "id": "other-workspace",
            "scope_type": "workspace",
            "workspace_id": "workspace-b",
            "status": "approved",
        },
    }

    rows = await store.list_approved_workspace_tasks()

    assert sorted(row["id"] for row in rows) == ["approved", "other-workspace"]
