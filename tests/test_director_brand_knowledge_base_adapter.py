from types import SimpleNamespace

import pytest

from domain.content.topic_selector import TopicSelector, UNCONFIGURED_CATEGORY
from domain.content import topic_selector as topic_selector_module
from services.director.orchestration.contracts import MissionTaskContext
from services.director.orchestration import knowledge_base_adapter as adapter_module
from services.director.orchestration.knowledge_base_adapter import (
    BrandKnowledgeBaseMissionAdapter,
)


class _EmptyKnowledgeRepository:
    def find_by_brand(self, brand_id, workspace_id):
        assert brand_id == "brand-a"
        assert workspace_id == "workspace-a"
        return []


def test_knowledge_base_only_topic_selector_never_uses_brand_or_platform_fallbacks():
    brand = SimpleNamespace(
        id="brand-a",
        workspace_id="workspace-a",
        name="Brand A",
        custom_topics={"General": ["A topic from custom configuration"]},
    )
    selector = TopicSelector(
        brand=brand,
        knowledge_repo=_EmptyKnowledgeRepository(),
        knowledge_base_only=True,
    )

    topic, category = selector.pick()
    assert category == UNCONFIGURED_CATEGORY
    assert "no topic source configured" in topic.lower()


class _Query:
    def __init__(self, rows):
        self.rows = rows
        self.filters = {}
        self.in_filters = {}

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, key, value):
        self.filters[key] = value
        return self

    def in_(self, key, values):
        self.in_filters[key] = set(values)
        return self

    def limit(self, *_args, **_kwargs):
        return self

    def execute(self):
        rows = [
            row for row in self.rows
            if all(row.get(key) == value for key, value in self.filters.items())
            and all(row.get(key) in values for key, values in self.in_filters.items())
        ]
        return SimpleNamespace(data=rows)


class _Supabase:
    def __init__(
        self, *, case_status="approved", include_promotion=True,
        include_revocation=False,
    ):
        self.brand_query = _Query([{
            "id": "brand-a",
            "workspace_id": "workspace-a",
            "name": "Brand A",
            "slug": "brand-a",
            "style_category": "professional",
        }])
        self.case_query = _Query([{
            "id": "case-1",
            "knowledge_entry_id": "kb-entry-1",
            "workspace_id": "workspace-a",
            "brand_id": "brand-a",
            "source_id": "source-1",
            "source_url": "https://example.com/manual",
            "trust_class": "official_documentation",
            "content_sha256": "b74f212e36a1852eef2d3a0b2a6d43ddba647c3893aa7814c2cd36b22126bb67",
            "review_status": case_status,
            "reviewed_by": "human-reviewer-1",
            "reviewed_at": "2026-12-01T10:00:00+00:00",
        }])
        promotion_events = []
        if include_promotion:
            promotion_events.append({
                "case_id": "case-1",
                "knowledge_entry_id": "kb-entry-1",
                "workspace_id": "workspace-a",
                "brand_id": "brand-a",
                "event_type": "promoted",
                "content_sha256": "b74f212e36a1852eef2d3a0b2a6d43ddba647c3893aa7814c2cd36b22126bb67",
                "source_id": "source-1",
                "source_url": "https://example.com/manual",
            })
        if include_revocation:
            promotion_events.append({
                "case_id": "case-1",
                "knowledge_entry_id": "kb-entry-1",
                "workspace_id": "workspace-a",
                "brand_id": "brand-a",
                "event_type": "revoked",
                "content_sha256": "b74f212e36a1852eef2d3a0b2a6d43ddba647c3893aa7814c2cd36b22126bb67",
                "source_id": "source-1",
                "source_url": "https://example.com/manual",
            })
        self.promotion_query = _Query(promotion_events)

    def table(self, name):
        if name == "brands":
            return self.brand_query
        if name == "knowledge_evidence_review_cases":
            return self.case_query
        if name == "knowledge_evidence_promotion_events":
            return self.promotion_query
        raise AssertionError(f"Unexpected table: {name}")


@pytest.mark.asyncio
async def test_adapter_returns_only_exact_brand_workspace_knowledge_material(monkeypatch):
    client = _Supabase()
    entry = SimpleNamespace(
        id="kb-entry-1",
        brand_id="brand-a",
        workspace_id="workspace-a",
        title="Customer onboarding",
        content="Our onboarding process helps customers complete setup confidently.",
        metadata={
            "title": "Customer onboarding",
            "verified": True,
            "evidence_review_case_id": "case-1",
            "evidence_content_sha256": "b74f212e36a1852eef2d3a0b2a6d43ddba647c3893aa7814c2cd36b22126bb67",
            "source_id": "source-1",
            "source_url": "https://example.com/manual",
        },
    )
    calls = {}

    class FakeRepository:
        def __init__(self, supabase_client):
            calls["repository_client"] = supabase_client

        def find_by_brand(self, requested_brand_id, requested_workspace_id):
            assert requested_brand_id == "brand-a"
            assert requested_workspace_id == "workspace-a"
            return [entry]

    class FakeSelector:
        def __init__(self, **kwargs):
            calls["selector"] = kwargs

        def pick(self):
            return "Customer onboarding", "Customer Experience"

    class FakeKnowledgeBase:
        def __init__(self, **kwargs):
            calls["knowledge_base"] = kwargs

        async def initialize(self):
            calls["initialized"] = True

        async def search(self, query, **kwargs):
            calls["search"] = (query, kwargs)
            return [(entry, 0.91)]

    monkeypatch.setattr(adapter_module, "KnowledgeRepository", FakeRepository)
    monkeypatch.setattr(adapter_module, "TopicSelector", FakeSelector)
    monkeypatch.setattr(adapter_module, "KnowledgeBase", FakeKnowledgeBase)

    context = MissionTaskContext(
        task_id="task-kb",
        mission_id="mission-a",
        workspace_id="workspace-a",
        capability="knowledge.retrieve_brand_material",
        objective="Retrieve brand knowledge for this content mission.",
        inputs={"brand_id": "brand-a"},
        correlation_id="corr-a",
    )
    result = await BrandKnowledgeBaseMissionAdapter(client).invoke(context)

    assert result.status == "completed"
    assert result.authority == "none"
    assert result.side_effect_class == "read_only"
    assert result.source_metadata["internet_research_used"] is False
    assert result.evidence[0]["ref"] == "kdo-kb:kb-entry-1"
    assert result.summary.startswith("KB_TOPIC: Customer onboarding")
    assert calls["repository_client"] is client
    assert calls["selector"]["knowledge_base_only"] is True
    assert calls["selector"]["knowledge_repo"].find_by_brand(
        "brand-a", "workspace-a"
    ) == [entry]
    assert calls["knowledge_base"]["brand_id"] == "brand-a"
    assert result.source_metadata["knowledge_base_review_or_promotion_required"] is False
    assert result.source_metadata["eligible_entry_count"] == 1
    assert calls["knowledge_base"]["workspace_id"] == "workspace-a"
    assert calls["search"][0] == "Customer onboarding"
    assert client.brand_query.filters == {
        "id": "brand-a",
        "workspace_id": "workspace-a",
    }



def test_runtime_uses_selected_kb_topic_as_drafting_topic():
    from services.director.orchestration.runtime import MissionOrchestrationRuntime

    merged = MissionOrchestrationRuntime._merge_advisory_dependency_context(
        {"topic": "generic planner topic", "brief": "generic brief"},
        [{
            "task_id": "task-kb",
            "status": "advisory_completed",
            "engine_id": "knowledge_base",
            "capability": "knowledge.retrieve_brand_material",
            "summary": (
                "KB_TOPIC: Customer onboarding\n"
                "KB_CATEGORY: Customer Experience\n"
                "KB_SOURCE_MATERIAL:\nSource excerpt"
            ),
            "findings": [],
            "evidence": [
                {"ref": "kdo-kb:entry-1", "title": "Onboarding"},
                {"ref": "kdo-kb:entry-2", "title": "Setup"},
                {"ref": "kdo-kb:entry-3", "title": "Support"},
            ],
        }],
    )
    assert merged["topic"] == "Customer onboarding"
    assert "Customer onboarding" in merged["brief"]
    assert "KB_SOURCE_MATERIAL" in merged["source_material"]
    serialized = merged["source_material"].split(
        "KDO_ADVISORY_DEPENDENCY_CONTEXT_JSON:", 1
    )[1]
    dependency = __import__("json").loads(serialized)[0]
    assert [item["ref"] for item in dependency["evidence"]] == [
        "kdo-kb:entry-1",
        "kdo-kb:entry-2",
        "kdo-kb:entry-3",
    ]



@pytest.mark.asyncio
async def test_new_nature_uses_exact_scripture_kb_lookup_without_full_index(monkeypatch):
    from services import new_nature_scripture_context

    client = _Supabase()
    calls = {}

    class FakeRepository:
        def __init__(self, supabase_client):
            calls["repository_client"] = supabase_client

    class FakeSelector:
        def __init__(self, **kwargs):
            calls["selector"] = kwargs

        def pick(self):
            return "John 3:1-3 — Bible passage study", "New Testament Bible Studies"

    class FakeKnowledgeBase:
        def __init__(self, **kwargs):
            calls["knowledge_base"] = kwargs

        async def initialize(self):
            raise AssertionError("New Nature must not hydrate its full verse corpus")

        async def search(self, *_args, **_kwargs):
            raise AssertionError("New Nature must use exact scripture references")

        async def find_scripture_entries_by_references(self, references):
            calls["references"] = references
            return [
                SimpleNamespace(
                    id=f"verse-{verse}",
                    brand_id="brand-a",
                    workspace_id="workspace-a",
                    title=f"John 3:{verse}",
                    content=f"Internal Bible corpus text for John 3:{verse}.",
                    metadata={"scripture_reference": f"John 3:{verse}", "title": f"John 3:{verse}"},
                )
                for verse in range(1, 4)
            ]

    monkeypatch.setattr(adapter_module, "KnowledgeRepository", FakeRepository)
    monkeypatch.setattr(adapter_module, "TopicSelector", FakeSelector)
    monkeypatch.setattr(adapter_module, "KnowledgeBase", FakeKnowledgeBase)
    monkeypatch.setattr(adapter_module, "_is_new_nature_brand", lambda _brand: True)
    monkeypatch.setattr(
        new_nature_scripture_context,
        "is_lightweight_web_scripture_passage",
        lambda _entry, **_kwargs: True,
    )

    context = MissionTaskContext(
        task_id="task-kb-scripture",
        mission_id="mission-a",
        workspace_id="workspace-a",
        capability="knowledge.retrieve_brand_material",
        objective="Retrieve the selected Bible passage from the brand Knowledge Base.",
        inputs={"brand_id": "brand-a"},
        correlation_id="corr-scripture",
    )
    result = await BrandKnowledgeBaseMissionAdapter(client).invoke(context)

    assert result.status == "completed"
    assert calls["references"] == [
        "John 3:1-3", "John 3:1", "John 3:2", "John 3:3"
    ]
    assert len(result.evidence) == 3
    assert result.source_metadata["internet_research_used"] is False



def test_knowledge_base_only_selector_applies_exact_brand_theme_allowlist(monkeypatch):
    monkeypatch.setattr(
        topic_selector_module,
        "_load_topic_presets",
        lambda: {
            "ships-and-shrugs": {
                "style_category": "professional",
                "knowledge_themes": ["system_design"],
            }
        },
    )
    entries = [
        SimpleNamespace(
            id="cache-entry",
            brand_id="brand-a",
            workspace_id="workspace-a",
            doc_type="knowledge_chunk",
            content="Cache invalidation details.",
            metadata={"theme": "system_design", "title": "Cache invalidation and stale data"},
        ),
        SimpleNamespace(
            id="kmp-entry",
            brand_id="brand-a",
            workspace_id="workspace-a",
            doc_type="knowledge_chunk",
            content="KMP string matching details.",
            metadata={"theme": "data_structures", "title": "KMP string matching"},
        ),
        SimpleNamespace(
            id="agent-entry",
            brand_id="brand-a",
            workspace_id="workspace-a",
            doc_type="knowledge_chunk",
            content="Agent orchestration details.",
            metadata={"theme": "ai_engineering", "title": "Agent orchestration"},
        ),
    ]

    class Repository:
        def find_by_brand(self, brand_id, workspace_id):
            assert brand_id == "brand-a"
            assert workspace_id == "workspace-a"
            return entries

    brand = SimpleNamespace(
        id="brand-a",
        workspace_id="workspace-a",
        name="Ships & Shrugs",
        slug="ships-and-shrugs",
        style_category="professional",
    )
    selector = TopicSelector(
        brand=brand,
        knowledge_repo=Repository(),
        knowledge_base_only=True,
    )

    assert selector.all_categories() == ["System Design"]
    assert selector.topics_for("System Design") == [
        "Cache invalidation and stale data"
    ]


@pytest.mark.asyncio
async def test_one_shared_adapter_serves_multiple_brands_without_cross_brand_leakage(monkeypatch):
    """The production registry reuses one adapter; only scoped context changes."""
    brands = {
        ("workspace-a", "brand-a"): {
            "id": "brand-a", "workspace_id": "workspace-a",
            "name": "Brand A", "slug": "brand-a", "style_category": "professional",
        },
        ("workspace-a", "brand-b"): {
            "id": "brand-b", "workspace_id": "workspace-a",
            "name": "Brand B", "slug": "brand-b", "style_category": "professional",
        },
    }
    entries = {
        "brand-a": SimpleNamespace(
            id="kb-a", brand_id="brand-a", workspace_id="workspace-a",
            title="Brand A topic", content="Private source material for Brand A.",
            metadata={"title": "Brand A topic"},
        ),
        "brand-b": SimpleNamespace(
            id="kb-b", brand_id="brand-b", workspace_id="workspace-a",
            title="Brand B topic", content="Private source material for Brand B.",
            metadata={"title": "Brand B topic"},
        ),
    }
    queried_tables = []

    class BrandQuery:
        def __init__(self):
            self.filters = {}

        def select(self, *_args, **_kwargs):
            return self

        def eq(self, key, value):
            self.filters[key] = value
            return self

        def limit(self, *_args, **_kwargs):
            return self

        def execute(self):
            row = brands.get((
                self.filters.get("workspace_id"), self.filters.get("id")
            ))
            return SimpleNamespace(data=[row] if row else [])

    class ReadOnlyClient:
        def table(self, name):
            queried_tables.append(name)
            assert name == "brands", "diagnostic must not query review/promotion ledgers"
            return BrandQuery()

    class FakeRepository:
        def __init__(self, supabase_client):
            assert supabase_client is client

        def find_by_brand(self, brand_id, workspace_id):
            assert workspace_id == "workspace-a"
            return [entries[brand_id]]

    class FakeSelector:
        def __init__(self, *, brand, **_kwargs):
            self.brand = brand

        def pick(self):
            return f"{self.brand.name} topic", "General"

    class FakeKnowledgeBase:
        def __init__(self, *, brand_id, workspace_id, repository):
            assert workspace_id == "workspace-a"
            self.entry = entries[brand_id]

        async def initialize(self):
            return None

        async def search(self, _query, **_kwargs):
            return [(self.entry, 0.95)]

    client = ReadOnlyClient()
    monkeypatch.setattr(adapter_module, "KnowledgeRepository", FakeRepository)
    monkeypatch.setattr(adapter_module, "TopicSelector", FakeSelector)
    monkeypatch.setattr(adapter_module, "KnowledgeBase", FakeKnowledgeBase)
    monkeypatch.setattr(adapter_module, "_knowledge_themes_for_brand", lambda _brand: None)
    monkeypatch.setattr(adapter_module, "_is_new_nature_brand", lambda _brand: False)

    # Deliberately instantiate once, as build_default_adapter_registry does.
    shared_adapter = BrandKnowledgeBaseMissionAdapter(client)
    results = []
    for brand_id in ("brand-a", "brand-b"):
        context = MissionTaskContext(
            task_id=f"task-{brand_id}",
            mission_id=f"mission-{brand_id}",
            workspace_id="workspace-a",
            capability="knowledge.retrieve_brand_material",
            objective="Read this brand's own Knowledge Base material.",
            inputs={"brand_id": brand_id},
            correlation_id=f"corr-{brand_id}",
        )
        results.append(await shared_adapter.invoke(context))

    assert [result.status for result in results] == ["completed", "completed"]
    assert [result.source_metadata["brand_id"] for result in results] == [
        "brand-a", "brand-b"
    ]
    assert [result.evidence[0]["ref"] for result in results] == [
        "kdo-kb:kb-a", "kdo-kb:kb-b"
    ]
    assert "Private source material for Brand A." in results[0].summary
    assert "Private source material for Brand B." not in results[0].summary
    assert "Private source material for Brand B." in results[1].summary
    assert "Private source material for Brand A." not in results[1].summary
    assert all(result.authority == "none" for result in results)
    assert all(result.side_effect_class == "read_only" for result in results)
    assert all(
        result.source_metadata["knowledge_base_review_or_promotion_required"] is False
        for result in results
    )
    assert queried_tables == ["brands", "brands"]
