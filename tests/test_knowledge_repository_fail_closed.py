"""Regression tests for knowledge repository persistence and indexing failures."""

from unittest.mock import Mock

import pytest

from repositories.knowledge_repository import KnowledgeRepository


class FailingQuery:
    def select(self, *_args, **_kwargs):
        return self

    def eq(self, *_args, **_kwargs):
        return self

    def gt(self, *_args, **_kwargs):
        return self

    def order(self, *_args, **_kwargs):
        return self

    def limit(self, *_args, **_kwargs):
        return self

    def upsert(self, *_args, **_kwargs):
        return self

    def delete(self):
        return self

    def execute(self):
        raise OSError("simulated Supabase outage")


class FailingSupabase:
    def table(self, _name):
        return FailingQuery()


def test_save_raises_when_supabase_persistence_fails():
    repo = KnowledgeRepository(supabase_client=FailingSupabase())
    entity = Mock()
    entity.id = "kb-test-record"
    entity.model_dump.return_value = {"id": entity.id}

    with pytest.raises(RuntimeError, match="could not be persisted"):
        repo.save(entity)

    assert entity.id not in repo._in_memory


def test_find_by_brand_raises_when_supabase_read_fails():
    repo = KnowledgeRepository(supabase_client=FailingSupabase())

    with pytest.raises(RuntimeError, match="could not be loaded"):
        repo.find_by_brand("brand-shipsandshrugs-550cb543", "workspace-test")


class EmptyResult:
    data = []


class EmptyUpsertQuery:
    def upsert(self, *_args, **_kwargs):
        return self

    def execute(self):
        return EmptyResult()


class EmptyUpsertSupabase:
    def table(self, _name):
        return EmptyUpsertQuery()


def test_save_raises_when_upsert_is_not_confirmed():
    repo = KnowledgeRepository(supabase_client=EmptyUpsertSupabase())
    entity = Mock()
    entity.id = "kb-unconfirmed-record"
    entity.model_dump.return_value = {"id": entity.id}

    with pytest.raises(RuntimeError, match="could not be persisted"):
        repo.save(entity)

    assert entity.id not in repo._in_memory


def test_find_by_id_raises_when_supabase_read_fails():
    repo = KnowledgeRepository(supabase_client=FailingSupabase())

    with pytest.raises(RuntimeError, match="could not be loaded"):
        repo.find_by_id("kb-test-record")


def test_find_by_workspace_raises_when_supabase_read_fails():
    repo = KnowledgeRepository(supabase_client=FailingSupabase())

    with pytest.raises(RuntimeError, match="could not be loaded"):
        repo.find_by_workspace("ws-test")


def test_delete_raises_when_supabase_delete_fails():
    repo = KnowledgeRepository(supabase_client=FailingSupabase())

    with pytest.raises(RuntimeError, match="could not be deleted"):
        repo.delete("kb-test-record")


class RecordingKnowledgeQuery:
    def __init__(self, rows):
        self.rows = list(rows)
        self.filters = []
        self.in_filters = []
        self.selected = None
        self.limit_value = None
        self.last_id = None
        self.contains = None

    def select(self, fields, *_args, **_kwargs):
        self.selected = fields
        return self

    def eq(self, key, value):
        self.filters.append((key, value))
        return self

    def in_(self, key, values):
        self.in_filters.append((key, set(values)))
        return self

    def gt(self, key, value):
        assert key == "id"
        self.last_id = value
        return self

    def order(self, *_args, **_kwargs):
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def ilike(self, key, pattern):
        assert key == "content"
        self.contains = pattern.strip("%").casefold()
        return self

    def execute(self):
        rows = self.rows
        for key, value in self.filters:
            rows = [row for row in rows if _knowledge_value(row, key) == value]
        for key, values in self.in_filters:
            rows = [row for row in rows if _knowledge_value(row, key) in values]
        if self.last_id is not None:
            rows = [row for row in rows if str(row.get("id") or "") > self.last_id]
        if self.contains is not None:
            rows = [row for row in rows if self.contains in str(row.get("content") or "").casefold()]
        rows = sorted(rows, key=lambda row: str(row.get("id") or ""))
        return type("Result", (), {"data": rows[:self.limit_value]})()


def _knowledge_value(row, key):
    if key.startswith("metadata->>"):
        return str((row.get("metadata") or {}).get(key.split("->>", 1)[1]) or "")
    return row.get(key)


class RecordingKnowledgeClient:
    def __init__(self, rows):
        self.rows = rows
        self.queries = []

    def table(self, name):
        assert name == "knowledge_entries"
        query = RecordingKnowledgeQuery(self.rows)
        self.queries.append(query)
        return query


def test_topic_candidates_use_metadata_projection_and_exact_workspace_brand_scope():
    rows = [
        {
            "id": "a-1", "brand_id": "brand-a", "workspace_id": "workspace-a",
            "doc_type": "knowledge_chunk",
            "metadata": {"title": "Cache invalidation", "theme": "system_design"},
            "content": "large body that must not be selected for topic discovery",
        },
        {
            "id": "b-1", "brand_id": "brand-a", "workspace_id": "workspace-b",
            "doc_type": "knowledge_chunk",
            "metadata": {"title": "Other workspace", "theme": "system_design"},
            "content": "must not leak",
        },
        {
            "id": "c-1", "brand_id": "brand-b", "workspace_id": "workspace-a",
            "doc_type": "knowledge_chunk",
            "metadata": {"title": "Other brand", "theme": "system_design"},
            "content": "must not leak",
        },
        {
            "id": "d-1", "brand_id": "brand-a", "workspace_id": "workspace-a",
            "doc_type": "knowledge_chunk",
            "metadata": {"title": "Other theme", "theme": "data_structures"},
            "content": "must not be selected",
        },
    ]
    client = RecordingKnowledgeClient(rows)
    repo = KnowledgeRepository(supabase_client=client)

    candidates = repo.find_topic_candidates_by_brand(
        "brand-a", "workspace-a", allowed_themes={"system_design"}
    )

    assert [entry.id for entry in candidates] == ["a-1"]
    assert candidates[0].content == ""
    assert client.queries[0].selected == "id,brand_id,workspace_id,doc_type,metadata"
    assert candidates[0].title == "Cache invalidation"
    assert ("brand_id", "brand-a") in client.queries[0].filters
    assert ("workspace_id", "workspace-a") in client.queries[0].filters
    assert client.queries[0].in_filters == [
        ("metadata->>theme", {"system_design"})
    ]


def test_bounded_topic_material_lookup_returns_only_matching_scoped_sources():
    rows = [
        {
            "id": "a-1", "brand_id": "brand-a", "workspace_id": "workspace-a",
            "doc_type": "knowledge_chunk",
            "content": "Cache invalidation prevents stale data from persisting.",
            "metadata": {"title": "Cache invalidation", "theme": "system_design"},
        },
        {
            "id": "b-1", "brand_id": "brand-a", "workspace_id": "workspace-b",
            "doc_type": "knowledge_chunk",
            "content": "Private source from another workspace.",
            "metadata": {"title": "Cache invalidation", "theme": "system_design"},
        },
        {
            "id": "c-1", "brand_id": "brand-b", "workspace_id": "workspace-a",
            "doc_type": "knowledge_chunk", "title": "Cache invalidation",
            "content": "Private source from another brand.",
            "metadata": {"title": "Cache invalidation", "theme": "system_design"},
        },
    ]
    client = RecordingKnowledgeClient(rows)
    repo = KnowledgeRepository(supabase_client=client)

    entries = repo.find_by_brand_topic(
        "brand-a", "workspace-a", "Cache invalidation",
        allowed_themes={"system_design"}, limit=4,
    )

    assert [entry.id for entry in entries] == ["a-1"]
    assert entries[0].content.startswith("Cache invalidation prevents")
    assert entries[0].title == "Cache invalidation"
    assert all(
        query.selected == "id,workspace_id,brand_id,content,doc_type,metadata"
        for query in client.queries
    )
    assert all(query.contains is None for query in client.queries)
    assert all(
        ("brand_id", "brand-a") in query.filters
        and ("workspace_id", "workspace-a") in query.filters
        for query in client.queries
    )


def test_knowledge_entry_hydrates_title_from_metadata_without_database_title_column():
    from models.knowledge_entry import KnowledgeEntry

    entry = KnowledgeEntry(
        id="kb-title",
        workspace_id="workspace-a",
        brand_id="brand-a",
        content="Knowledge content",
        metadata={"title": "Metadata-backed title"},
    )

    assert entry.title == "Metadata-backed title"
