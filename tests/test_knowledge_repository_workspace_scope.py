from models.knowledge_entry import KnowledgeEntry
from repositories.knowledge_repository import KnowledgeRepository


def _entry(record_id, workspace_id):
    return KnowledgeEntry(
        id=record_id,
        workspace_id=workspace_id,
        brand_id="brand-shared-id",
        content=f"Knowledge for {workspace_id}",
        doc_type="knowledge_chunk",
        metadata={},
    )


def test_find_by_brand_returns_only_entries_from_requested_workspace():
    repo = KnowledgeRepository()
    repo.save(_entry("kb-a", "workspace-a"))
    repo.save(_entry("kb-b", "workspace-b"))

    results = repo.find_by_brand("brand-shared-id", "workspace-a")

    assert [entry.id for entry in results] == ["kb-a"]


def test_find_by_brand_requires_workspace_scope():
    repo = KnowledgeRepository()
    repo.save(_entry("kb-a", "workspace-a"))

    try:
        repo.find_by_brand("brand-shared-id", "")
    except ValueError as exc:
        assert "workspace_id is required" in str(exc)
    else:
        raise AssertionError("unscoped knowledge lookup should be rejected")


def test_supabase_query_filters_by_both_brand_and_workspace():
    class RecordingQuery:
        def __init__(self):
            self.filters = []

        def select(self, *_args, **_kwargs):
            return self

        def eq(self, key, value):
            self.filters.append((key, value))
            return self

        def gt(self, key, value):
            self.filters.append((key, value))
            return self

        def order(self, *_args, **_kwargs):
            return self

        def limit(self, *_args, **_kwargs):
            return self

        def execute(self):
            return type("Result", (), {"data": []})()

    class RecordingSupabase:
        def __init__(self):
            self.query = RecordingQuery()

        def table(self, _name):
            return self.query

    supabase = RecordingSupabase()
    repo = KnowledgeRepository(supabase_client=supabase)

    assert repo.find_by_brand("brand-shared-id", "workspace-a") == []
    assert supabase.query.filters == [
        ("brand_id", "brand-shared-id"),
        ("workspace_id", "workspace-a"),
    ]


def test_topic_selector_uses_brand_workspace_for_kb_topics():
    from types import SimpleNamespace

    from domain.content.topic_selector import _build_categories_from_knowledge_base

    entry = KnowledgeEntry(
        id="kb-topic-a",
        workspace_id="workspace-a",
        brand_id="brand-shared-id",
        content="B-tree indexes support ordered lookups.",
        metadata={"theme": "databases", "title": "B-tree indexes"},
    )

    class ScopedRepository:
        def __init__(self):
            self.args = None

        def find_by_brand(self, brand_id, workspace_id):
            self.args = (brand_id, workspace_id)
            return [entry]

    repo = ScopedRepository()
    brand = SimpleNamespace(
        id="brand-shared-id",
        name="Brand A",
        workspace_id="workspace-a",
    )

    categories = _build_categories_from_knowledge_base(brand, repo)

    assert repo.args == ("brand-shared-id", "workspace-a")
    assert categories == {"Databases": ["B-tree indexes"]}


def test_topic_selector_refuses_kb_lookup_without_workspace():
    from types import SimpleNamespace

    from domain.content.topic_selector import _build_categories_from_knowledge_base

    class UnscopedRepository:
        called = False

        def find_by_brand(self, *_args):
            self.called = True
            return []

    for workspace_id in (None, "default", "unbound", "platform"):
        repo = UnscopedRepository()
        brand = SimpleNamespace(
            id="brand-shared-id",
            name="Brand A",
            workspace_id=workspace_id,
        )
        assert _build_categories_from_knowledge_base(brand, repo) is None
        assert repo.called is False



def test_find_by_brand_paginates_beyond_the_postgrest_default_row_cap():
    from types import SimpleNamespace

    records = [
        {
            "id": f"kb-{index:05d}",
            "workspace_id": "workspace-a",
            "brand_id": "brand-shared-id",
            "content": f"Knowledge record {index}",
            "doc_type": "knowledge_chunk",
            "metadata": {},
        }
        for index in range(1205)
    ]

    class PagedQuery:
        def __init__(self):
            self.filters = []
            self.page_limit = 1000

        def select(self, *_args, **_kwargs):
            return self

        def eq(self, key, value):
            self.filters.append((key, value))
            return self

        def gt(self, key, value):
            self.filters.append((key, value))
            return self

        def order(self, *_args, **_kwargs):
            return self

        def limit(self, value):
            self.page_limit = value
            return self

        def execute(self):
            selected = records
            for key, value in self.filters:
                if key == "brand_id":
                    selected = [row for row in selected if row["brand_id"] == value]
                elif key == "workspace_id":
                    selected = [row for row in selected if row["workspace_id"] == value]
                elif key == "id":
                    selected = [row for row in selected if row["id"] > value]
            selected = sorted(selected, key=lambda row: row["id"])
            return SimpleNamespace(data=selected[: self.page_limit])

    class PagedSupabase:
        def table(self, _name):
            return PagedQuery()

    results = KnowledgeRepository(supabase_client=PagedSupabase()).find_by_brand(
        "brand-shared-id", "workspace-a"
    )

    assert len(results) == 1205
    assert results[0].id == "kb-00000"
    assert results[-1].id == "kb-01204"
    assert all(entry.workspace_id == "workspace-a" for entry in results)
    assert all(entry.brand_id == "brand-shared-id" for entry in results)


def test_exact_scripture_repository_lookup_is_tenant_scoped():
    def scripture_entry(record_id, workspace, brand, reference, doc_type="bible_passage_text"):
        return KnowledgeEntry(
            id=record_id,
            workspace_id=workspace,
            brand_id=brand,
            content=f"Text of {reference}",
            doc_type=doc_type,
            metadata={
                "source_type": (
                    "bible_passage_text"
                    if doc_type == "bible_passage_text"
                    else "devotional_commentary"
                ),
                "scripture_reference": reference,
            },
        )

    repo = KnowledgeRepository()
    repo.save(scripture_entry(
        "web-john-316", "workspace-a", "brand-a", "John 3:16"
    ))
    repo.save(scripture_entry(
        "other-workspace", "workspace-b", "brand-a", "John 3:16"
    ))
    repo.save(scripture_entry(
        "other-brand", "workspace-a", "brand-b", "John 3:16"
    ))
    repo.save(scripture_entry(
        "reflection", "workspace-a", "brand-a", "John 3:16",
        doc_type="scripture_reflection",
    ))
    repo.save(scripture_entry(
        "web-romans-828", "workspace-a", "brand-a", "Romans 8:28"
    ))

    found = repo.find_scripture_entries_by_references(
        "brand-a", "workspace-a", ["John 3:16"]
    )

    assert [entry.id for entry in found] == ["web-john-316"]


def test_supabase_exact_scripture_lookup_uses_brand_workspace_and_reference_filters():
    from types import SimpleNamespace

    selected = {
        "id": "web-john-316",
        "workspace_id": "workspace-a",
        "brand_id": "brand-a",
        "content": "For God so loved the world.",
        "doc_type": "bible_passage_text",
        "metadata": {
            "source_type": "bible_passage_text",
            "scripture_reference": "John 3:16",
        },
    }

    class Query:
        def __init__(self):
            self.filters = []
            self.references = None

        def select(self, *_args, **_kwargs):
            return self

        def eq(self, key, value):
            self.filters.append((key, value))
            return self

        def in_(self, key, values):
            self.references = (key, values)
            return self

        def limit(self, _value):
            return self

        def execute(self):
            return SimpleNamespace(data=[selected])

    class Supabase:
        def __init__(self):
            self.query = Query()

        def table(self, _name):
            return self.query

    supabase = Supabase()
    repo = KnowledgeRepository(supabase_client=supabase)
    found = repo.find_scripture_entries_by_references(
        "brand-a", "workspace-a", ["John 3:16", "John 3:17"]
    )

    assert [entry.id for entry in found] == ["web-john-316"]
    assert supabase.query.filters == [
        ("brand_id", "brand-a"),
        ("workspace_id", "workspace-a"),
        ("doc_type", "bible_passage_text"),
        ("metadata->>source_type", "bible_passage_text"),
    ]
    assert supabase.query.references == (
        "metadata->>scripture_reference", ["John 3:16", "John 3:17"]
    )



def test_bounded_scripture_term_lookup_is_tenant_scoped_and_filters_untrusted_rows():
    from types import SimpleNamespace

    selected = {
        "id": "web-hope",
        "workspace_id": "workspace-a",
        "brand_id": "brand-a",
        "content": "The Lord is our refuge and strength.",
        "doc_type": "bible_passage_text",
        "metadata": {"source_type": "bible_passage_text", "scripture_reference": "Psalm 46:1"},
    }
    wrong_workspace = {
        **selected, "id": "wrong-workspace", "workspace_id": "workspace-b"
    }
    excluded = {
        **selected,
        "id": "excluded",
        "metadata": {
            **selected["metadata"],
            "retrieval_excluded": True,
        },
    }

    class Query:
        def __init__(self):
            self.filters = []
            self.search_filter = None
            self.limit_value = None

        def select(self, *_args, **_kwargs):
            return self

        def eq(self, key, value):
            self.filters.append((key, value))
            return self

        def or_(self, value):
            self.search_filter = value
            return self

        def limit(self, value):
            self.limit_value = value
            return self

        def execute(self):
            return SimpleNamespace(data=[selected, wrong_workspace, excluded])

    class Supabase:
        def __init__(self):
            self.query = Query()

        def table(self, _name):
            return self.query

    supabase = Supabase()
    found = KnowledgeRepository(supabase_client=supabase).find_scripture_entries_by_terms(
        "brand-a", "workspace-a", ["strength", "hope"], limit=250
    )

    assert [entry.id for entry in found] == ["web-hope"]
    assert supabase.query.filters == [
        ("brand_id", "brand-a"),
        ("workspace_id", "workspace-a"),
        ("doc_type", "bible_passage_text"),
        ("metadata->>source_type", "bible_passage_text"),
    ]
    assert supabase.query.search_filter == (
        "content.ilike.*strength*,content.ilike.*hope*"
    )
    assert supabase.query.limit_value == 250


def test_bounded_scripture_term_lookup_rejects_empty_or_unscoped_requests():
    import pytest

    repo = KnowledgeRepository()
    with pytest.raises(ValueError, match="brand_id is required"):
        repo.find_scripture_entries_by_terms("", "workspace-a", ["hope"])
    with pytest.raises(ValueError, match="workspace_id is required"):
        repo.find_scripture_entries_by_terms("brand-a", "", ["hope"])
    assert repo.find_scripture_entries_by_terms("brand-a", "workspace-a", []) == []
