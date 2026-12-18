from types import SimpleNamespace

from domain.content import topic_selector
from services.director.orchestration.knowledge_base_adapter import (
    _entry_matches_allowed_themes,
)


def _entry(title, theme):
    return SimpleNamespace(
        id=title,
        brand_id="brand-a",
        workspace_id="workspace-a",
        title=title,
        content=f"Material about {title}",
        metadata={"title": title, "theme": theme},
    )


def test_director_theme_mode_does_not_create_cross_topic_comparisons(monkeypatch):
    monkeypatch.setattr(
        topic_selector,
        "_load_topic_presets",
        lambda: {
            "ships-and-shrugs": {
                "style_category": "professional",
                "knowledge_themes": ["system_design"],
            }
        },
    )
    entries = [
        _entry("Zero trust and mutual TLS", "system_design"),
        _entry("B-trees and LSM-trees", "system_design"),
        _entry("Graph algorithms", "data_structures"),
    ]

    class Repository:
        def find_by_brand(self, brand_id, workspace_id):
            assert (brand_id, workspace_id) == ("brand-a", "workspace-a")
            return entries

    brand = SimpleNamespace(
        id="brand-a",
        workspace_id="workspace-a",
        slug="ships-and-shrugs",
        style_category="professional",
        name="Ships & Shrugs",
    )
    categories = topic_selector._build_categories_from_knowledge_base(
        brand,
        Repository(),
        allowed_themes=topic_selector._knowledge_themes_for_brand(brand),
    )

    assert categories == {
        "System Design": ["Zero trust and mutual TLS", "B-trees and LSM-trees"]
    }
    assert all(" vs " not in topic for topics in categories.values() for topic in topics)


def test_director_retrieval_rejects_semantic_matches_outside_allowed_theme():
    allowed = {"system_design"}

    assert _entry_matches_allowed_themes(_entry("mTLS", "system_design"), allowed)
    assert not _entry_matches_allowed_themes(_entry("Union find", "data_structures"), allowed)
    assert not _entry_matches_allowed_themes(_entry("Missing theme", ""), allowed)
    assert _entry_matches_allowed_themes(_entry("legacy", "data_structures"), None)
