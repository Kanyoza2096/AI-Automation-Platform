from types import SimpleNamespace

from domain.content.topic_selector import TopicSelector


def _brand(**overrides):
    values = {
        "id": "brand-f762c6f893b1",
        "workspace_id": "ws-e6eb6528d5b9",
        "name": "New Nature in Christ Community",
        "slug": "new-nature-in-christ-community",
        "style_category": "devotional",
        "custom_topics": {"Prayer": ["legacy arbitrary prayer topic"]},
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_new_nature_rotates_between_old_testament_new_testament_and_devotional():
    entries = []
    for book, testament, order in (
        ("Genesis", "Old Testament", 1),
        ("Matthew", "New Testament", 40),
    ):
        for verse in range(1, 9):
            entries.append(SimpleNamespace(
                doc_type="bible_passage_text",
                metadata={
                    "source_type": "bible_passage_text",
                    "book_name": book,
                    "book_order": order,
                    "testament": testament,
                    "chapter": 1,
                    "verse": verse,
                },
            ))

    # Archived devotional source text must not be reintroduced as a topic.
    entries.append(SimpleNamespace(
        doc_type="scripture_reflection",
        metadata={
            "source": "spurgeon_morneve",
            "theme": "prayer",
            "archived": True,
            "retrieval_excluded": True,
        },
        content="Archived devotional text",
    ))

    class Repository:
        def find_by_brand(self, brand_id, workspace_id):
            assert brand_id == "brand-f762c6f893b1"
            assert workspace_id == "ws-e6eb6528d5b9"
            return entries

    selector = TopicSelector(brand=_brand(), knowledge_repo=Repository())

    assert selector.all_categories() == [
        "Old Testament Bible Studies",
        "New Testament Bible Studies",
        "Devotional Reflections",
    ]
    assert selector.topics_for("Old Testament Bible Studies") == [
        "Genesis 1:1-8 — Bible passage study"
    ]
    assert selector.topics_for("New Testament Bible Studies") == [
        "Matthew 1:1-8 — Bible passage study"
    ]
    devotional_topics = selector.topics_for("Devotional Reflections")
    assert "Devotional reflection on prayer in Scripture" in devotional_topics
    assert len(devotional_topics) >= 15
    assert all("Archived devotional text" not in topic for topic in devotional_topics)
    assert "legacy arbitrary prayer topic" not in str(selector.topics_for("Devotional Reflections"))


def test_new_nature_devotional_topic_is_a_theme_prompt_not_a_citation_override():
    class EmptyRepository:
        def find_by_brand(self, _brand_id, _workspace_id):
            return []

    selector = TopicSelector(brand=_brand(), knowledge_repo=EmptyRepository())

    # Devotional prompts are available, but a Bible corpus is still required
    # before this brand is considered configured.
    assert selector.all_categories() == ["unconfigured"]
    assert selector.is_configured() is False
