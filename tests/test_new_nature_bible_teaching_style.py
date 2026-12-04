from types import SimpleNamespace

from services.content_engine import ContentEngine
from services.prompt_builder import (
    PromptBuilder,
    StyleRegistry,
    build_format_block,
    resolve_spec_for_style,
)
from domain.content.topic_selector import TopicSelector


def _new_nature_brand(**overrides):
    values = {
        "id": "brand-new-nature-test",
        "workspace_id": "platform",
        "name": "New Nature in Christ Community",
        "slug": "new-nature-in-christ-community",
        "tone": "warm",
        "language": "en",
        "audience_description": "Christian community seeking Scripture understanding",
        "style_category": "bible_teaching",
        "custom_style_guide": (
            "ANTI-REPETITION: vary passages and avoid repeating the same central claim."
        ),
        "hashtags": None,
        "platform": "facebook",
        "topic_axes": {},
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_bible_teaching_registry_extends_existing_brand_guide():
    brand = _new_nature_brand()
    guide, source = StyleRegistry().resolve_for_brand(brand)

    assert source == "registry:bible_teaching+custom"
    assert "BALANCED BIBLE TEACHING AND DEVOTIONAL REFLECTION" in guide
    assert "ANTI-REPETITION" in guide
    assert "EXISTING BRAND-SPECIFIC EDITORIAL GUIDANCE (preserved)" in guide


def test_other_custom_brand_guides_remain_full_overrides():
    brand = _new_nature_brand(
        style_category="devotional",
        custom_style_guide="Existing devotional-only brand guidance.",
        name="Another Christian Brand",
        slug="another-christian-brand",
    )

    guide, source = StyleRegistry().resolve_for_brand(brand)

    assert source == "custom"
    assert guide == "Existing devotional-only brand guidance."
    assert "BALANCED BIBLE TEACHING" not in guide


def test_detailed_bible_teaching_gets_larger_facebook_format_only():
    bible_spec = resolve_spec_for_style(
        "facebook", "registry:bible_teaching+custom"
    )
    ordinary_spec = resolve_spec_for_style("facebook", "custom")

    assert (bible_spec.min_words, bible_spec.max_words, bible_spec.target_words) == (
        120, 420, 300
    )
    assert (bible_spec.min_paragraphs, bible_spec.max_paragraphs) == (4, 8)
    assert (ordinary_spec.min_words, ordinary_spec.max_words) == (80, 220)
    assert ordinary_spec.target_words == 180


def test_bible_teaching_length_scales_down_when_retrieved_context_is_thin():
    spec = resolve_spec_for_style("facebook", "registry:bible_teaching")

    rich_context = " ".join(["Passage context and supporting explanation."] * 100)
    rich_block = build_format_block(
        spec, structured=False, knowledge_context=rich_context
    )
    thin_block = build_format_block(
        spec, structured=False, knowledge_context="John 3:1-8"
    )
    empty_block = build_format_block(
        spec, structured=False, knowledge_context=None
    )

    assert "Target 300 words" in rich_block
    assert "Target 140 words" in thin_block
    assert "Target 140 words" in empty_block


def test_bible_teaching_prompt_preserves_custom_instructions_and_source_limits():
    brand = _new_nature_brand()
    profile = SimpleNamespace(
        build_system_prompt=lambda **_kwargs: "Test system profile."
    )
    source = (
        "[source_id=legacy-spurgeon-1;verified=false]\n"
        "A devotional reflection that references John 3:3."
    )

    prompt = PromptBuilder().build_post_prompt(
        brand=brand,
        ai_profile=profile,
        topic="John 3:1-8 — Jesus teaches Nicodemus about new birth",
        knowledge_context=source,
        platform="facebook",
    )

    assert "BALANCED BIBLE TEACHING AND DEVOTIONAL REFLECTION" in prompt
    assert "ANTI-REPETITION" in prompt
    assert "Unverified or verification-unspecified passages: 1" in prompt
    assert "must not support empirical, numerical, performance" in prompt
    assert "distinguish what the passage explicitly says" in prompt.lower()
    assert "actual passage text and enough surrounding context" in prompt
    assert "secondary commentary, not the biblical text" in prompt
    assert "BIBLE PASSAGE SOURCE GATE — NO VERIFIED PASSAGE SOURCE WAS RETRIEVED" in prompt
    assert "Do not present a verse-by-verse explanation" in prompt


def test_bible_teaching_uses_more_prose_tokens_without_changing_other_brands():
    assert ContentEngine._max_output_tokens(
        _new_nature_brand()
    ) == 900
    assert ContentEngine._max_output_tokens(
        _new_nature_brand(style_category="devotional")
    ) == 400


def test_prompt_cache_key_changes_when_editorial_style_changes():
    brand = _new_nature_brand()
    profile = SimpleNamespace(id="profile-test")
    before = ContentEngine._cache_key(
        brand, profile, "John 3:1-8", structured=False
    )
    brand.style_category = "devotional"
    after = ContentEngine._cache_key(
        brand, profile, "John 3:1-8", structured=False
    )

    assert before != after


def test_new_nature_topic_preset_adds_teaching_categories_without_replacing_existing_topics():
    existing_topics = {
        "Daily Verse": ["John 3:16"],
        "Faith Reflection": ["trust in God"],
        "Encouragement": ["morning encouragement"],
        "Prayer": ["prayer for peace"],
        "Worship": ["worship and praise"],
    }
    brand = _new_nature_brand(custom_topics=existing_topics)

    selector = TopicSelector(brand=brand)

    categories = selector.all_categories()
    assert len(categories) == 9
    assert "Scripture Explained" in categories
    assert "Bible Chapter Studies" in categories
    assert "Difficult Passages" in categories
    assert "Biblical Themes" in categories
    assert selector.topics_for("Daily Verse") == ["John 3:16"]
    assert selector.topics_for("Prayer") == ["prayer for peace"]
    assert len(selector.topics_for("Scripture Explained")) >= 8
    assert existing_topics == {
        "Daily Verse": ["John 3:16"],
        "Faith Reflection": ["trust in God"],
        "Encouragement": ["morning encouragement"],
        "Prayer": ["prayer for peace"],
        "Worship": ["worship and praise"],
    }


def test_new_nature_topic_preset_is_not_applied_to_other_styles_or_brands():
    devotional_brand = _new_nature_brand(
        style_category="devotional",
        custom_topics={"Prayer": ["prayer for peace"]},
    )
    other_brand = _new_nature_brand(
        slug="another-christian-page",
        name="Another Christian Page",
        custom_topics={"Prayer": ["prayer for peace"]},
    )

    devotional_selector = TopicSelector(brand=devotional_brand)
    other_selector = TopicSelector(brand=other_brand)

    assert devotional_selector.all_categories() == ["Prayer"]
    assert other_selector.all_categories() == ["Prayer"]


def test_verified_passage_source_does_not_trigger_missing_source_gate():
    brand = _new_nature_brand()
    profile = SimpleNamespace(
        build_system_prompt=lambda **_kwargs: "Test system profile."
    )
    source = (
        "[source_id=verified-passage-1;verified=true]\n"
        "John 3:1-8 (translation identified): passage text and surrounding context."
    )

    prompt = PromptBuilder().build_post_prompt(
        brand=brand,
        ai_profile=profile,
        topic="John 3:1-8 — Jesus teaches Nicodemus about new birth",
        knowledge_context=source,
        platform="facebook",
    )

    assert "BIBLE PASSAGE SOURCE GATE — NO VERIFIED PASSAGE SOURCE WAS RETRIEVED" not in prompt
    assert "PASSAGE SOURCE GATE" not in prompt
