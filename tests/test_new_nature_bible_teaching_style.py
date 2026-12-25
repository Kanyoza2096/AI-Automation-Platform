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

    assert StyleRegistry().infer_style_for(brand) == "bible_teaching"
    assert source == "registry:bible_teaching+custom"
    assert "BALANCED BIBLE TEACHING AND DEVOTIONAL REFLECTION" in guide
    assert "ANTI-REPETITION" in guide
    assert "EXISTING BRAND-SPECIFIC EDITORIAL GUIDANCE (preserved)" in guide


def test_new_nature_runtime_style_override_applies_to_persisted_devotional_profile():
    brand = _new_nature_brand(
        style_category="devotional",
        custom_style_guide="Keep this New Nature custom instruction.",
    )

    guide, source = StyleRegistry().resolve_for_brand(brand)

    assert StyleRegistry().infer_style_for(brand) == "bible_teaching"
    assert source == "registry:bible_teaching+custom"
    assert "BALANCED BIBLE TEACHING AND DEVOTIONAL REFLECTION" in guide
    assert "Keep this New Nature custom instruction." in guide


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
    ) == 900
    assert ContentEngine._max_output_tokens(
        _new_nature_brand(
            name="Another Christian Brand",
            slug="another-christian-brand",
            style_category="devotional",
        )
    ) == 400


def test_prompt_cache_key_uses_runtime_style_and_profile_fingerprint():
    brand = _new_nature_brand(style_category="bible_teaching")
    profile = SimpleNamespace(id="profile-test", system_prompt_override="First profile prompt")
    before = ContentEngine._cache_key(
        brand, profile, "John 3:1-8", structured=False
    )
    brand.style_category = "devotional"
    same_runtime_style = ContentEngine._cache_key(
        brand, profile, "John 3:1-8", structured=False
    )
    assert before == same_runtime_style

    profile.system_prompt_override = "Updated profile prompt"
    updated_profile = ContentEngine._cache_key(
        brand, profile, "John 3:1-8", structured=False
    )
    assert updated_profile != same_runtime_style


def test_new_nature_topics_come_only_from_scoped_bible_corpus_not_legacy_custom_topics():
    old_topics = {
        "Daily Verse": ["John 3:16"],
        "Faith Reflection": ["trust in God"],
        "Encouragement": ["morning encouragement"],
        "Prayer": ["prayer for peace"],
        "Worship": ["holy is His name"],
    }
    entries = []
    for verse in range(1, 18):
        entries.append(SimpleNamespace(
            doc_type="bible_passage_text",
            metadata={
                "source_type": "bible_passage_text",
                "book_name": "Proverbs",
                "book_order": 20,
                "testament": "Old Testament",
                "chapter": 3,
                "verse": verse,
            },
        ))
    entries.append(SimpleNamespace(
        doc_type="scripture_reflection",
        metadata={"theme": "devotional", "scripture": "Jeremiah 8:20"},
    ))
    entries.append(SimpleNamespace(
        doc_type="bible_passage_text",
        metadata={
            "source_type": "bible_passage_text",
            "book_name": "Psalms",
            "book_order": 19,
            "testament": "Old Testament",
            "chapter": 23,
            "verse": 1,
            "retrieval_excluded": True,
        },
    ))

    class Repository:
        def find_by_brand(self, brand_id, workspace_id):
            assert brand_id == "brand-new-nature-test"
            assert workspace_id == "workspace-new-nature"
            return entries

    brand = _new_nature_brand(
        workspace_id="workspace-new-nature",
        custom_topics=old_topics,
        style_category="devotional",
    )
    selector = TopicSelector(brand=brand, knowledge_repo=Repository())

    assert selector.all_categories() == ["Old Testament Bible Studies"]
    assert selector.topics_for("Old Testament Bible Studies") == [
        "Proverbs 3:1-8 — Bible passage study",
        "Proverbs 3:9-16 — Bible passage study",
    ]
    assert all("Daily Verse" not in category for category in selector.all_categories())
    assert "holy is His name" not in selector.topics_for("Old Testament Bible Studies")


def test_new_nature_without_eligible_bible_topics_fails_closed_instead_of_using_legacy_topics():
    brand = _new_nature_brand(
        workspace_id="workspace-new-nature",
        custom_topics={"Prayer": ["prayer for peace"]},
    )

    class EmptyRepository:
        def find_by_brand(self, _brand_id, _workspace_id):
            return []

    selector = TopicSelector(brand=brand, knowledge_repo=EmptyRepository())

    assert selector.all_categories() == ["unconfigured"]
    assert selector.is_configured() is False


def test_new_nature_topic_rules_do_not_change_other_brands():
    devotional_brand = _new_nature_brand(
        style_category="devotional",
        custom_topics={"Prayer": ["prayer for peace"]},
        slug="another-christian-page",
        name="Another Christian Page",
    )
    other_selector = TopicSelector(brand=devotional_brand)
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


def _promoted_scripture_entry(
    *,
    workspace_id="workspace-new-nature",
    brand_id="brand-new-nature-test",
    reference="John 3:1-8",
    content="Jesus teaches Nicodemus about the necessity of new birth.",
    source_url="https://scripture.example.org/kjv/john/3",
    source_id="publisher-source:kjv:john-3",
    source_name="Test Public-Domain Scripture Publisher",
    translation="KJV",
    translation_version="1769 edition",
    entry_id="kb-scripture-john-3",
    trust_class="publisher_primary",
):
    import hashlib
    from services.autonomous_knowledge_evidence_reviewer import (
        build_source_snapshot_attestation,
    )

    secret = "test-scripture-snapshot-secret"
    snapshot_text = f"{reference} — {content}"
    attestation = build_source_snapshot_attestation(
        secret=secret,
        workspace_id=workspace_id,
        source_id=source_id,
        source_url=source_url,
        trust_class=trust_class,
        snapshot_text=snapshot_text,
    )
    content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
    metadata = {
        **attestation,
        "source_id": source_id,
        "source_url": source_url,
        "source_type": "bible_passage_text",
        "source_name": source_name,
        "trust_class": trust_class,
        "verified": True,
        "scripture_reference": reference,
        "translation": translation,
        "translation_version": translation_version,
        "rights_status": "public_domain",
        "rights_basis": "Publisher declares this edition public domain in the stated jurisdiction.",
        "passage_text_sha256": content_hash,
        "evidence_content_sha256": content_hash,
        "evidence_review_case_id": "review-case-123",
        "evidence_reviewed_by": "human:workspace-admin",
        "evidence_reviewed_at": "2026-12-04T12:00:00Z",
    }
    return SimpleNamespace(
        id=entry_id,
        brand_id=brand_id,
        workspace_id=workspace_id,
        doc_type="bible_passage_text",
        content=content,
        metadata=metadata,
    ), secret


def test_only_promoted_passage_with_signed_snapshot_and_rights_is_eligible():
    from services.scripture_passage_evidence import is_promoted_scripture_passage

    entry, secret = _promoted_scripture_entry()
    assert is_promoted_scripture_passage(
        entry,
        workspace_id="workspace-new-nature",
        brand_id="brand-new-nature-test",
        requested_reference="John 3:1–8",
        snapshot_secret=secret,
    )

    assert not is_promoted_scripture_passage(
        entry,
        workspace_id="another-workspace",
        brand_id="brand-new-nature-test",
        snapshot_secret=secret,
    )
    assert not is_promoted_scripture_passage(
        entry,
        workspace_id="workspace-new-nature",
        brand_id="brand-new-nature-test",
        requested_reference="Romans 8:1-4",
        snapshot_secret=secret,
    )


def test_scripture_range_parser_expands_only_bounded_same_chapter_ranges():
    from services.scripture_passage_evidence import scripture_verse_references

    assert scripture_verse_references("John 3:1-4") == [
        "John 3:1", "John 3:2", "John 3:3", "John 3:4"
    ]
    assert scripture_verse_references("1 Corinthians 13:4–6") == [
        "1 Corinthians 13:4", "1 Corinthians 13:5", "1 Corinthians 13:6"
    ]
    assert scripture_verse_references("John 3:1-4:2") == []
    assert scripture_verse_references("John 3:8-2") == []
    assert scripture_verse_references("Psalm 119:1-176") == []


def test_range_aggregation_requires_every_individually_promoted_verse_and_same_source():
    from services.scripture_passage_evidence import collect_promoted_scripture_verse_range

    verses = []
    secret = "test-scripture-snapshot-secret"
    for number in range(1, 5):
        entry, _ = _promoted_scripture_entry(
            reference=f"John 3:{number}",
            content=f"Individually sourced verse {number}.",
            source_id=f"publisher-source:kjv:john-3:{number}",
            entry_id=f"kb-scripture-john-3-{number}",
        )
        verses.append(entry)

    complete = collect_promoted_scripture_verse_range(
        verses,
        requested_reference="John 3:1-4",
        workspace_id="workspace-new-nature",
        brand_id="brand-new-nature-test",
        snapshot_secret=secret,
    )
    assert [entry.metadata["scripture_reference"] for entry in complete] == [
        "John 3:1", "John 3:2", "John 3:3", "John 3:4"
    ]

    # One missing verse must not produce a partial range.
    assert collect_promoted_scripture_verse_range(
        verses[:-1],
        requested_reference="John 3:1-4",
        workspace_id="workspace-new-nature",
        brand_id="brand-new-nature-test",
        snapshot_secret=secret,
    ) == []

    mixed_edition = list(verses)
    entry, _ = _promoted_scripture_entry(
        reference="John 3:4",
        content="Same verse from another edition.",
        source_id="publisher-source:other-edition:john-3:4",
        translation="WEB",
        translation_version="2020 edition",
        entry_id="kb-scripture-john-3-other-4",
    )
    mixed_edition[-1] = entry
    assert collect_promoted_scripture_verse_range(
        mixed_edition,
        requested_reference="John 3:1-4",
        workspace_id="workspace-new-nature",
        brand_id="brand-new-nature-test",
        snapshot_secret=secret,
    ) == []

    mixed_trust_class = list(verses)
    entry, _ = _promoted_scripture_entry(
        reference="John 3:4",
        content="Same verse from a separately classified source.",
        source_id="publisher-source:kjv:john-3:4-other-trust",
        trust_class="secondary_reference",
        entry_id="kb-scripture-john-3-other-trust-4",
    )
    mixed_trust_class[-1] = entry
    assert collect_promoted_scripture_verse_range(
        mixed_trust_class,
        requested_reference="John 3:1-4",
        workspace_id="workspace-new-nature",
        brand_id="brand-new-nature-test",
        snapshot_secret=secret,
    ) == []


def test_knowledge_base_exact_scripture_lookup_is_tenant_scoped():
    import asyncio
    from services.knowledge_base import KnowledgeBase

    valid, _secret = _promoted_scripture_entry(
        reference="John 3:1",
        content="Jesus answered.",
        source_id="publisher-source:john-3:1",
    )
    wrong_brand, _secret = _promoted_scripture_entry(
        reference="John 3:2",
        content="Jesus continued.",
        source_id="publisher-source:john-3:2",
        brand_id="another-brand",
        entry_id="kb-scripture-john-3-wrong-brand",
    )
    wrong_type = SimpleNamespace(
        id="commentary-entry",
        workspace_id="workspace-new-nature",
        brand_id="brand-new-nature-test",
        doc_type="scripture_reflection",
        content="Commentary on John 3:1",
        metadata={"source_type": "devotional_commentary", "scripture_reference": "John 3:1"},
    )

    class Repository:
        def find_by_brand(self, _brand_id, _workspace_id):
            return [valid, wrong_brand, wrong_type]

    async def run():
        kb = KnowledgeBase(
            brand_id="brand-new-nature-test",
            workspace_id="workspace-new-nature",
            repository=Repository(),
        )
        await kb.initialize()
        return await kb.find_scripture_entries_by_references(
            ["John 3:1", "John 3:2"]
        )

    found = asyncio.run(run())
    assert [entry.metadata["scripture_reference"] for entry in found] == ["John 3:1"]


def test_bible_knowledge_context_aggregates_complete_range_from_exact_verse_lookup(monkeypatch):
    import asyncio
    import services.knowledge_base as knowledge_base
    from workflows.post_workflow import KnowledgeContextStep

    verses = []
    secret = "test-scripture-snapshot-secret"
    for number in range(1, 5):
        entry, _ = _promoted_scripture_entry(
            reference=f"John 3:{number}",
            content=f"Verified text of John 3:{number}.",
            source_id=f"publisher-source:kjv:john-3:{number}",
            entry_id=f"kb-scripture-john-3-{number}",
        )
        verses.append(entry)

    class RangeKnowledgeBase:
        def __init__(self, **_kwargs):
            pass

        async def initialize(self):
            raise AssertionError(
                "explicit Scripture references should not hydrate the full knowledge index"
            )

        async def search(self, _topic, top_k=3):
            return []

        async def find_scripture_entries_by_references(self, references):
            assert references == [
                "John 3:1-4", "John 3:1", "John 3:2", "John 3:3", "John 3:4"
            ]
            return verses

    monkeypatch.setattr(knowledge_base, "KnowledgeBase", RangeKnowledgeBase)
    monkeypatch.setenv("KDO_KB_SOURCE_SNAPSHOT_HMAC_SECRET", secret)
    brand = SimpleNamespace(
        id="brand-new-nature-test",
        name="New Nature in Christ Community",
        slug="new-nature-in-christ-community",
        workspace_id="workspace-new-nature",
        style_category="bible_teaching",
    )
    step = KnowledgeContextStep(brand, knowledge_repo=object())

    async def no_recent_posts():
        return []

    monkeypatch.setattr(step, "_load_recent_posts", no_recent_posts)
    context = {"topic": "John 3:1-4 — Jesus teaches Nicodemus about new birth"}
    evidence = asyncio.run(step.async_run(context))

    assert len(evidence) == 4
    assert context["knowledge_context"].count(";verified=true]") == 4
    assert "verified_passage_range=John 3:1-4" in context["knowledge_context"]
    assert "individually_verified_verses=4/4" in context["knowledge_context"]
    assert all(item["metadata"]["verified"] is True for item in evidence)


def test_verified_flag_alone_cannot_qualify_a_scripture_passage():
    from services.scripture_passage_evidence import is_promoted_scripture_passage

    entry, _secret = _promoted_scripture_entry()
    entry.metadata = {
        "verified": True,
        "source_type": "bible_passage_text",
        "scripture_reference": "John 3:1-8",
        "translation": "KJV",
        "source_url": "https://scripture.example.org/john-3",
        "source_id": "client-supplied-id",
    }

    assert not is_promoted_scripture_passage(
        entry,
        workspace_id="workspace-new-nature",
        brand_id="brand-new-nature-test",
        snapshot_secret="missing-snapshot-secret",
    )


def test_spurgeon_legacy_record_is_classified_as_devotional_commentary_not_scripture():
    from services.scripture_passage_evidence import (
        format_legacy_devotional_context,
        is_legacy_devotional_commentary,
    )

    entry = SimpleNamespace(
        id="kb-spurgeon-1",
        doc_type="scripture_reflection",
        content="A devotional reflection that discusses Numbers 11:23.",
        metadata={
            "source": "spurgeon_morneve",
            "scripture": "Numbers 11:23",
            "date": "June 8",
            "time_of_day": "evening",
        },
    )

    assert is_legacy_devotional_commentary(entry)

    # Reversible metadata exclusion suppresses this entry from retrieval
    # without deleting it or changing its lightweight-review state.
    entry.metadata["retrieval_excluded"] = True
    assert not is_legacy_devotional_commentary(entry)
    entry.metadata.pop("retrieval_excluded")

    context = format_legacy_devotional_context(entry)
    assert ";verified=false]" in context
    assert "source_type=devotional_commentary" in context
    assert "not the biblical passage text" in context
    assert ";verified=true]" not in context


def test_bible_knowledge_context_uses_promoted_passage_and_keeps_spurgeon_unverified(monkeypatch):
    import asyncio
    import services.knowledge_base as knowledge_base
    from workflows.post_workflow import KnowledgeContextStep

    passage, secret = _promoted_scripture_entry()
    spurgeon = SimpleNamespace(
        id="kb-spurgeon-john-3",
        brand_id="brand-new-nature-test",
        workspace_id="workspace-new-nature",
        doc_type="scripture_reflection",
        content="A historical devotional reflection about new birth.",
        metadata={
            "source": "spurgeon_morneve",
            "scripture": "John 3:1-8",
            "date": "May 1",
            "time_of_day": "morning",
        },
    )
    forged = SimpleNamespace(
        id="kb-forged-passage",
        brand_id="brand-new-nature-test",
        workspace_id="workspace-new-nature",
        doc_type="bible_passage_text",
        content="A passage supplied without evidence review or signed provenance.",
        metadata={
            "source_type": "bible_passage_text",
            "verified": True,
            "scripture_reference": "John 3:1-8",
        },
    )

    class FakeKnowledgeBase:
        def __init__(self, **_kwargs):
            pass

        async def initialize(self):
            return None

        async def search(self, _topic, top_k=3):
            return [(passage, 0.99), (spurgeon, 0.91), (forged, 0.89)][:top_k]

    monkeypatch.setattr(knowledge_base, "KnowledgeBase", FakeKnowledgeBase)
    # Verify with the same test secret used to sign the source fixture.
    import services.scripture_passage_evidence as scripture_evidence
    monkeypatch.setenv("KDO_KB_SOURCE_SNAPSHOT_HMAC_SECRET", secret)

    brand = SimpleNamespace(
        id="brand-new-nature-test",
        name="New Nature in Christ Community",
        slug="new-nature-in-christ-community",
        workspace_id="workspace-new-nature",
        style_category="bible_teaching",
    )
    step = KnowledgeContextStep(brand, knowledge_repo=object())

    async def no_recent_posts():
        return []

    monkeypatch.setattr(step, "_load_recent_posts", no_recent_posts)
    context = {"topic": "John 3:1-8 — Jesus teaches Nicodemus about new birth"}

    evidence = asyncio.run(step.async_run(context))

    assert [item["source_id"] for item in evidence] == [
        "publisher-source:kjv:john-3"
    ]
    assert context["knowledge_context"].count(";verified=true]") == 1
    assert "source_type=bible_passage_text" in context["knowledge_context"]
    assert "translation=KJV" in context["knowledge_context"]
    assert "source_type=devotional_commentary" in context["knowledge_context"]
    assert "not the biblical passage text" in context["knowledge_context"]
    assert "historical devotional reflection about new birth" in context["knowledge_context"]
    assert "supplied without evidence review" not in context["knowledge_context"]


def test_bible_knowledge_context_with_only_spurgeon_entries_does_not_unlock_exposition(monkeypatch):
    import asyncio
    import services.knowledge_base as knowledge_base
    from workflows.post_workflow import KnowledgeContextStep

    spurgeon = SimpleNamespace(
        id="kb-spurgeon-john-3",
        brand_id="brand-new-nature-test",
        workspace_id="workspace-new-nature",
        doc_type="scripture_reflection",
        content="A historical devotional reflection about new birth.",
        metadata={
            "source": "spurgeon_morneve",
            "scripture": "John 3:1-8",
            "date": "May 1",
            "time_of_day": "morning",
        },
    )

    class CommentaryOnlyKnowledgeBase:
        def __init__(self, **_kwargs):
            pass

        async def initialize(self):
            return None

        async def search(self, _topic, top_k=3):
            return [(spurgeon, 0.9)]

    monkeypatch.setattr(knowledge_base, "KnowledgeBase", CommentaryOnlyKnowledgeBase)
    brand = SimpleNamespace(
        id="brand-new-nature-test",
        name="New Nature in Christ Community",
        slug="new-nature-in-christ-community",
        workspace_id="workspace-new-nature",
        style_category="devotional",
    )
    step = KnowledgeContextStep(brand, knowledge_repo=object())

    async def no_recent_posts():
        return []

    monkeypatch.setattr(step, "_load_recent_posts", no_recent_posts)
    context = {"topic": "John 3:1-8 — Jesus teaches Nicodemus about new birth"}

    import pytest
    from workflows.post_workflow import StepFailure

    with pytest.raises(StepFailure) as raised:
        asyncio.run(step.async_run(context))

    assert raised.value.code == "new_nature_scripture_context_unavailable"
    assert context["knowledge_evidence"] == []
    assert ";verified=true]" not in context["knowledge_context"]
    assert "source_type=devotional_commentary" in context["knowledge_context"]
    # Commentary alone is not enough to unlock detailed Scripture teaching.



def _scripture_intake_record(**overrides):
    record = {
        "scripture_reference": "John 3:1-8",
        "translation": "King James Version",
        "translation_version": "1769 edition",
        "content": "Jesus answered Nicodemus about being born again.",
        "source_name": "Example Scripture Publisher",
        "source_id": "publisher:kjv:john:3",
        "source_url": "https://scripture.example.org/kjv/john/3",
        "rights_status": "public_domain",
        "rights_basis": (
            "Submitter states this edition is public domain in the publisher's "
            "documented jurisdiction; independent review is still required."
        ),
    }
    record.update(overrides)
    return record


def test_scripture_intake_returns_unpersisted_candidate_with_hard_negative_governance_flags():
    from services.scripture_passage_intake import prepare_scripture_passage_candidate

    candidate = prepare_scripture_passage_candidate(
        _scripture_intake_record(),
        workspace_id="workspace-new-nature",
        brand_id="brand-new-nature-test",
    )

    assert candidate["doc_type"] == "bible_passage_text"
    assert candidate["workspace_id"] == "workspace-new-nature"
    assert candidate["brand_id"] == "brand-new-nature-test"
    assert candidate["metadata"]["intake_status"] == "candidate_only"
    assert candidate["metadata"]["rights_review_status"] == "not_reviewed"
    assert candidate["metadata"]["trusted_source_capture_status"] == "not_captured"
    assert candidate["metadata"]["evidence_review_status"] == "not_submitted"
    assert candidate["metadata"]["verified"] is False
    assert candidate["metadata"]["approval_granted"] is False
    assert candidate["metadata"]["publishing_evidence_authorized"] is False
    assert candidate["disposition"] == {
        "persisted": False,
        "source_fetched": False,
        "snapshot_signed": False,
        "review_created": False,
        "approved": False,
        "promoted": False,
        "publishing_authorized": False,
    }
    assert "source_snapshot_hmac" not in candidate["metadata"]
    assert "evidence_review_case_id" not in candidate["metadata"]


def test_scripture_intake_rejects_client_supplied_verification_or_gate_fields():
    import pytest
    from services.scripture_passage_intake import (
        ScripturePassageIntakeError,
        prepare_scripture_passage_candidate,
    )

    forged = _scripture_intake_record(verified=True)
    with pytest.raises(ScripturePassageIntakeError, match="governance_field"):
        prepare_scripture_passage_candidate(
            forged,
            workspace_id="workspace-new-nature",
            brand_id="brand-new-nature-test",
        )


def test_scripture_intake_uses_trusted_tenant_binding_not_record_fields():
    import pytest
    from services.scripture_passage_intake import (
        ScripturePassageIntakeError,
        prepare_scripture_passage_candidate,
    )

    with pytest.raises(ScripturePassageIntakeError, match="workspace_binding"):
        prepare_scripture_passage_candidate(
            _scripture_intake_record(),
            workspace_id="platform",
            brand_id="brand-new-nature-test",
        )

    candidate = prepare_scripture_passage_candidate(
        _scripture_intake_record(),
        workspace_id="trusted-workspace",
        brand_id="trusted-brand",
    )
    assert candidate["workspace_id"] == "trusted-workspace"
    assert candidate["brand_id"] == "trusted-brand"


def test_scripture_intake_fails_closed_on_invalid_reference_url_and_rights_claim():
    import pytest
    from services.scripture_passage_intake import (
        ScripturePassageIntakeError,
        prepare_scripture_passage_candidate,
    )

    invalid_records = [
        _scripture_intake_record(scripture_reference="John"),
        _scripture_intake_record(source_url="http://scripture.example.org/john/3"),
        _scripture_intake_record(source_url="https://user:pass@example.org/john/3"),
        _scripture_intake_record(rights_status="unknown"),
        _scripture_intake_record(rights_basis="public domain"),
    ]
    for record in invalid_records:
        with pytest.raises(ScripturePassageIntakeError):
            prepare_scripture_passage_candidate(
                record,
                workspace_id="workspace-new-nature",
                brand_id="brand-new-nature-test",
            )


def test_scripture_intake_candidates_are_deterministic_but_content_sensitive():
    from services.scripture_passage_intake import prepare_scripture_passage_candidate

    first = prepare_scripture_passage_candidate(
        _scripture_intake_record(),
        workspace_id="workspace-new-nature",
        brand_id="brand-new-nature-test",
    )
    same = prepare_scripture_passage_candidate(
        _scripture_intake_record(),
        workspace_id="workspace-new-nature",
        brand_id="brand-new-nature-test",
    )
    changed = prepare_scripture_passage_candidate(
        _scripture_intake_record(content="A different submitted passage text."),
        workspace_id="workspace-new-nature",
        brand_id="brand-new-nature-test",
    )

    assert first["candidate_id"] == same["candidate_id"]
    assert first["candidate_id"] != changed["candidate_id"]


def test_scripture_intake_candidate_cannot_qualify_for_verified_passage_retrieval():
    from types import SimpleNamespace
    from services.scripture_passage_evidence import is_promoted_scripture_passage
    from services.scripture_passage_intake import prepare_scripture_passage_candidate

    candidate = prepare_scripture_passage_candidate(
        _scripture_intake_record(),
        workspace_id="workspace-new-nature",
        brand_id="brand-new-nature-test",
    )
    entry = SimpleNamespace(
        id=candidate["candidate_id"],
        workspace_id=candidate["workspace_id"],
        brand_id=candidate["brand_id"],
        doc_type=candidate["doc_type"],
        content=candidate["content"],
        metadata=candidate["metadata"],
    )

    assert not is_promoted_scripture_passage(
        entry,
        workspace_id="workspace-new-nature",
        brand_id="brand-new-nature-test",
        snapshot_secret="unused-secret",
    )



def test_promoted_passage_rejects_credential_bearing_source_url_even_with_valid_attestation():
    from services.scripture_passage_evidence import is_promoted_scripture_passage

    entry, secret = _promoted_scripture_entry(
        source_url="https://user:password@scripture.example.org/kjv/john/3"
    )
    assert not is_promoted_scripture_passage(
        entry,
        workspace_id="workspace-new-nature",
        brand_id="brand-new-nature-test",
        requested_reference="John 3:1-8",
        snapshot_secret=secret,
    )

def test_range_aggregation_rejects_duplicate_source_ids_and_mixed_provenance():
    from services.scripture_passage_evidence import collect_promoted_scripture_verse_range

    secret = "test-scripture-snapshot-secret"

    duplicate_source = []
    for number in (1, 2):
        entry, _ = _promoted_scripture_entry(
            reference=f"John 3:{number}",
            content=f"Verified verse {number}.",
            source_id="publisher-source:kjv:john-3:duplicate",
            entry_id=f"kb-scripture-duplicate-{number}",
        )
        duplicate_source.append(entry)

    assert collect_promoted_scripture_verse_range(
        duplicate_source,
        requested_reference="John 3:1-2",
        workspace_id="workspace-new-nature",
        brand_id="brand-new-nature-test",
        snapshot_secret=secret,
    ) == []

    mixed_host = [
        _promoted_scripture_entry(
            reference="John 3:1",
            content="Verified verse one.",
            source_id="publisher-source:kjv:john-3:1",
            entry_id="kb-scripture-host-1",
        )[0],
        _promoted_scripture_entry(
            reference="John 3:2",
            content="Verified verse two.",
            source_id="publisher-source:kjv:john-3:2",
            source_url="https://alternate-scripture.example.org/kjv/john/3",
            entry_id="kb-scripture-host-2",
        )[0],
    ]
    assert collect_promoted_scripture_verse_range(
        mixed_host,
        requested_reference="John 3:1-2",
        workspace_id="workspace-new-nature",
        brand_id="brand-new-nature-test",
        snapshot_secret=secret,
    ) == []

    mixed_rights_basis = [
        _promoted_scripture_entry(
            reference="John 3:1",
            content="Verified verse one.",
            source_id="publisher-source:kjv:john-3:1",
            entry_id="kb-scripture-rights-1",
        )[0],
        _promoted_scripture_entry(
            reference="John 3:2",
            content="Verified verse two.",
            source_id="publisher-source:kjv:john-3:2",
            entry_id="kb-scripture-rights-2",
        )[0],
    ]
    mixed_rights_basis[1].metadata["rights_basis"] = (
        "A materially different licence statement supplied for this verse edition."
    )
    assert collect_promoted_scripture_verse_range(
        mixed_rights_basis,
        requested_reference="John 3:1-2",
        workspace_id="workspace-new-nature",
        brand_id="brand-new-nature-test",
        snapshot_secret=secret,
    ) == []


def _new_nature_web_entry(
    *, verse=1, content=None, workspace_id="workspace-new-nature",
    brand_id="brand-new-nature-test", chapter=3, book_code="JHN",
    book_name="John", retrieval_excluded=False,
):
    import hashlib

    content = content or {
        1: "Now there was a man of the Pharisees named Nicodemus, a ruler of the Jews.",
        2: "The same came to him by night, and said to him, Rabbi, we know that you are a teacher come from God.",
        3: "Jesus answered him, Most certainly, I tell you, unless one is born anew, he can't see God's Kingdom.",
    }[verse]
    chapter_width = 3 if book_code == "PSA" else 2
    archive_file = f"{book_code}{chapter:0{chapter_width}d}.htm"
    source_id = (
        f"ebible:web-classic-2020:{archive_file}:{book_code}:{chapter}:{verse}"
    )
    rights_basis = (
        "The supplied eBible.org archive copyright.htm states that the World English "
        "Bible is in the public domain and permits copying, publishing, distributing "
        "and quoting it freely. This records the source notice only; KDO rights review "
        "remains not_reviewed."
    )
    metadata = {
        "verse": verse,
        "chapter": chapter,
        "verified": False,
        "book_code": book_code,
        "book_name": book_name,
        "source_id": source_id,
        "source_url": f"https://ebible.org/eng-web/{archive_file}",
        "source_name": "eBible.org — World English Bible Classic",
        "source_type": "bible_passage_text",
        "translation": "World English Bible Classic",
        "translation_id": "WEB",
        "translation_version": "2020 stable text edition (as stated in source archive)",
        "scripture_reference": f"{book_name} {chapter}:{verse}",
        "source_archive_file": archive_file,
        "source_archive_name": "eng-web_html.zip",
        "source_archive_url": "https://ebible.org/Scriptures/eng-web_html.zip",
        "source_archive_sha256": (
            "0d26cb5c41cc53b928ff333b85635170c760beb14030ad7955ffb1d534a62d71"
        ),
        "source_dataset_file": "web_classic_66_verses.jsonl",
        "source_dataset_sha256": (
            "12d6c06e67b98d93cc84544f38fef589c980584ed8a5ffc7782ad965f224614c"
        ),
        "source_dataset_size_bytes": 20752372,
        "rights_status": "public_domain",
        "rights_basis": rights_basis,
        "rights_review_status": "not_reviewed",
        "trusted_source_capture_status": "not_captured",
        "evidence_review_status": "not_submitted",
        "intake_status": "candidate_only",
        "approval_granted": False,
        "publishing_evidence_authorized": False,
        "intake_content_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "retrieval_excluded": retrieval_excluded,
    }
    return SimpleNamespace(
        id=f"scripture-intake:test-john-3-{verse}",
        workspace_id=workspace_id,
        brand_id=brand_id,
        doc_type="bible_passage_text",
        content=content,
        metadata=metadata,
    )


def test_lightweight_web_scripture_accepts_only_exact_unverified_import_provenance():
    from services.new_nature_scripture_context import (
        is_lightweight_web_scripture_passage,
    )

    entry = _new_nature_web_entry()
    assert is_lightweight_web_scripture_passage(
        entry,
        workspace_id="workspace-new-nature",
        brand_id="brand-new-nature-test",
    )
    assert entry.metadata["verified"] is False
    assert entry.metadata["approval_granted"] is False
    assert entry.metadata["publishing_evidence_authorized"] is False
    assert entry.metadata["rights_review_status"] == "not_reviewed"
    assert entry.metadata["trusted_source_capture_status"] == "not_captured"
    assert entry.metadata["evidence_review_status"] == "not_submitted"

    wrong_workspace = _new_nature_web_entry(workspace_id="another-workspace")
    wrong_hash = _new_nature_web_entry()
    wrong_hash.content = "Text with a mismatched retained digest."
    forged_verified = _new_nature_web_entry()
    forged_verified.metadata["verified"] = True
    excluded = _new_nature_web_entry(retrieval_excluded=True)
    wrong_dataset = _new_nature_web_entry()
    wrong_dataset.metadata["source_dataset_sha256"] = "f" * 64

    for rejected in (
        wrong_workspace, wrong_hash, forged_verified, excluded, wrong_dataset,
    ):
        assert not is_lightweight_web_scripture_passage(
            rejected,
            workspace_id="workspace-new-nature",
            brand_id="brand-new-nature-test",
        )


def test_lightweight_web_scripture_accepts_three_digit_psalm_archive_paths():
    from services.new_nature_scripture_context import (
        is_lightweight_web_scripture_passage,
    )

    entry = _new_nature_web_entry(
        verse=1,
        chapter=1,
        book_code="PSA",
        book_name="Psalms",
    )

    assert entry.metadata["source_archive_file"] == "PSA001.htm"
    assert is_lightweight_web_scripture_passage(
        entry,
        workspace_id="workspace-new-nature",
        brand_id="brand-new-nature-test",
    )


def test_lightweight_web_range_requires_complete_distinct_same_provenance_verses():
    from services.new_nature_scripture_context import (
        collect_lightweight_web_scripture_verse_range,
        format_lightweight_web_scripture_context,
    )

    entries = [_new_nature_web_entry(verse=n) for n in (1, 2, 3)]
    selected = collect_lightweight_web_scripture_verse_range(
        entries,
        requested_reference="John 3:1-3",
        workspace_id="workspace-new-nature",
        brand_id="brand-new-nature-test",
    )
    assert [e.metadata["scripture_reference"] for e in selected] == [
        "John 3:1", "John 3:2", "John 3:3",
    ]
    assert len({e.metadata["source_id"] for e in selected}) == 3

    incomplete = collect_lightweight_web_scripture_verse_range(
        entries[:2],
        requested_reference="John 3:1-3",
        workspace_id="workspace-new-nature",
        brand_id="brand-new-nature-test",
    )
    assert incomplete == []

    mixed_host = [_new_nature_web_entry(verse=n) for n in (1, 2, 3)]
    mixed_host[1].metadata["source_url"] = (
        "https://alternate.example.org/eng-web/JHN3.htm"
    )
    assert collect_lightweight_web_scripture_verse_range(
        mixed_host,
        requested_reference="John 3:1-3",
        workspace_id="workspace-new-nature",
        brand_id="brand-new-nature-test",
    ) == []

    context = format_lightweight_web_scripture_context(
        selected, passage_reference="John 3:1-3"
    )
    assert "retrieval_gate=lightweight_web" in context
    assert context.count(";verified=false]") == 3
    assert ";verified=true]" not in context
    assert "Nicodemus" in context


def test_single_verse_topic_retrieves_surrounding_web_context():
    import asyncio
    from services.new_nature_scripture_context import load_new_nature_scripture_context
    from services.scripture_passage_evidence import normalize_scripture_reference

    # Synthetic content is used only to test contiguous range assembly.
    entries = [
        _new_nature_web_entry(
            verse=n,
            content=f"Synthetic unit-test verse {n} with distinct contextual wording.",
        )
        for n in range(1, 6)
    ]

    class ContextKnowledgeBase:
        async def search(
            self, _topic, top_k=40, doc_type=None,
            exclude_retrieval_excluded=False,
        ):
            assert doc_type == "bible_passage_text"
            assert exclude_retrieval_excluded is True
            return [(entries[1], 0.99)]

        async def find_scripture_entries_by_references(self, references):
            wanted = {
                normalize_scripture_reference(reference)
                for reference in references
            }
            return [
                entry for entry in entries
                if normalize_scripture_reference(
                    entry.metadata["scripture_reference"]
                ) in wanted
            ]

    result = asyncio.run(
        load_new_nature_scripture_context(
            ContextKnowledgeBase(),
            topic="John 3:2",
            workspace_id="workspace-new-nature",
            brand_id="brand-new-nature-test",
        )
    )

    assert result["passage_reference"] == "John 3:1-5"
    assert len(result["knowledge_evidence"]) == 5
    assert result["knowledge_context"].count(";verified=false]") == 5
    assert ";verified=true]" not in result["knowledge_context"]


def test_new_nature_lightweight_context_step_uses_unverified_web_records(monkeypatch):
    import asyncio
    import services.knowledge_base as knowledge_base
    from workflows.post_workflow import KnowledgeContextStep

    entries = [_new_nature_web_entry(verse=n) for n in (1, 2, 3)]

    class LightweightWebKnowledgeBase:
        def __init__(self, **_kwargs):
            pass

        async def initialize(self):
            raise AssertionError(
                "New Nature explicit-reference retrieval must not build the full KB index"
            )

        async def search(
            self, _topic, top_k=40, doc_type=None,
            exclude_retrieval_excluded=False,
        ):
            assert doc_type == "bible_passage_text"
            assert exclude_retrieval_excluded is True
            return [(entries[1], 0.95)]

        async def find_scripture_entries_by_references(self, references):
            from services.scripture_passage_evidence import normalize_scripture_reference
            wanted = {
                normalize_scripture_reference(reference)
                for reference in references
            }
            return [
                entry for entry in entries
                if normalize_scripture_reference(
                    entry.metadata["scripture_reference"]
                ) in wanted
            ]

    monkeypatch.setattr(
        knowledge_base, "KnowledgeBase", LightweightWebKnowledgeBase
    )
    brand = SimpleNamespace(
        id="brand-new-nature-test",
        name="New Nature in Christ Community",
        slug="new-nature-in-christ-community",
        workspace_id="workspace-new-nature",
        style_category="bible_teaching",
    )
    step = KnowledgeContextStep(brand, knowledge_repo=object())

    async def no_recent_posts():
        return []

    monkeypatch.setattr(step, "_load_recent_posts", no_recent_posts)
    context = {"topic": "John 3:1-3 — Jesus teaches Nicodemus about new birth"}

    evidence = asyncio.run(step.async_run(context))

    assert len(evidence) == 3
    assert context["scripture_context_status"]["retrieval_gate"] == "lightweight_web"
    assert context["scripture_context_status"]["verified"] is False
    assert ";verified=true]" not in context["knowledge_context"]
    assert context["knowledge_context"].count(";verified=false]") == 3
    assert all(item["verified"] is False for item in evidence)
    assert all(
        item["metadata"]["verified"] is False
        and item["metadata"]["approval_granted"] is False
        for item in evidence
    )


def test_lightweight_web_scripture_path_is_limited_to_new_nature_identity():
    from services.new_nature_scripture_context import is_new_nature_bible_teaching_brand

    assert is_new_nature_bible_teaching_brand(_new_nature_brand())
    assert not is_new_nature_bible_teaching_brand(
        _new_nature_brand(
            name="Another Christian Community",
            slug="another-christian-community",
        )
    )
    # The production brand keeps its persisted "devotional" selector;
    # the exact stable identity still receives the Bible-teaching runtime path.
    assert is_new_nature_bible_teaching_brand(
        _new_nature_brand(style_category="devotional")
    )
    assert not is_new_nature_bible_teaching_brand(
        _new_nature_brand(
            name="Another Christian Brand",
            slug="another-christian-brand",
            style_category="bible_teaching",
        )
    )


def test_bible_teaching_prompt_allows_close_reading_of_lightweight_web_text_without_claiming_verification():
    brand = _new_nature_brand()
    profile = SimpleNamespace(
        build_system_prompt=lambda **_kwargs: "Test system profile."
    )
    source = (
        "[passage_reference=John 3:1-3;retrieval_gate=lightweight_web;verified=false]\\n"
        "[source_id=ebible:web-classic-2020:JHN3.htm:JHN:3:1;"
        "retrieval_gate=lightweight_web;verified=false]\\n"
        "John 3:1 — a supplied verse text."
    )
    prompt = PromptBuilder().build_post_prompt(
        brand=brand,
        ai_profile=profile,
        topic="John 3:1-3 — new birth in Christ",
        knowledge_context=source,
        platform="facebook",
    )

    assert "LIGHTWEIGHT WEB SCRIPTURE CONTEXT" in prompt
    assert "You may explain the wording and sequence of the supplied verses in detail" in prompt
    assert "Do not describe them as KDO-verified" in prompt
    assert "BIBLE PASSAGE SOURCE GATE — NO VERIFIED PASSAGE SOURCE WAS RETRIEVED" not in prompt


def test_manual_posts_generation_routes_new_nature_through_shared_scripture_context():
    from pathlib import Path

    source = Path("api/routers/posts.py").read_text(encoding="utf-8")
    route_start = source.index('async def create_post(')
    route_end = source.index('@router.delete("/posts/{post_id}")', route_start)
    route = source[route_start:route_end]

    assert "is_new_nature_bible_teaching_brand" in route
    assert "KnowledgeContextStep" in route
    assert "_knowledge_step.async_run(_knowledge_context)" in route
    assert "knowledge_context=_knowledge_context.get(\"knowledge_context\")" in route
    assert "base_prompt=_base_prompt" in route
    assert "scripture_context_audit=_scripture_context_audit" in route
    assert "validate_new_nature_scripture_alignment" in route
    assert '_scripture_context_audit["reference_alignment"]' in route
    assert "_recent_rows = _knowledge_context.get(\"recent_posts\") or []" in route
    assert "RECENT PUBLISHED NEW NATURE POSTS — ANTI-REPETITION ONLY" in route
    assert 'str(body.brand_id or "") == "brand-f762c6f893b1"' in route
    assert 'str(workspace_id or "") == "ws-e6eb6528d5b9"' in route
    assert "_brand_obj is None" in route


def test_new_nature_workflow_without_repository_fails_closed():
    import asyncio
    import pytest
    from workflows.post_workflow import KnowledgeContextStep, StepFailure

    brand = SimpleNamespace(
        id="brand-new-nature-test",
        name="New Nature in Christ Community",
        slug="new-nature-in-christ-community",
        workspace_id="workspace-new-nature",
        style_category="bible_teaching",
    )
    step = KnowledgeContextStep(brand, knowledge_repo=None)

    with pytest.raises(StepFailure) as raised:
        asyncio.run(step.async_run({"topic": "rest in God's presence"}))

    assert raised.value.code == "new_nature_scripture_context_unavailable"


def test_new_nature_ignores_stale_devotional_system_prompt_override():
    brand = _new_nature_brand(style_category="devotional")
    profile = SimpleNamespace(
        system_prompt_override="STALE DEVOTIONAL PROFILE OVERRIDE",
        build_system_prompt=lambda **_kwargs: "STALE DEVOTIONAL PROFILE OVERRIDE",
    )

    prompt = PromptBuilder().build_post_prompt(
        brand=brand,
        ai_profile=profile,
        topic="prayer for the week",
        knowledge_context=(
            "[passage_reference=1 Thessalonians 5:15-19;retrieval_gate=lightweight_web;verified=false]\n"
            "[scripture_reference=1 Thessalonians 5:15;retrieval_gate=lightweight_web;verified=false]\n"
            "Pray without ceasing."
        ),
        platform="facebook",
    )

    assert "STALE DEVOTIONAL PROFILE OVERRIDE" not in prompt
    assert "Scripture-teaching editorial writer" in prompt
    assert "NEW NATURE SCRIPTURE REFERENCE LOCK" in prompt
    assert "Do not default to short generic encouragement" in prompt


def test_new_nature_scripture_alignment_accepts_only_retrieved_verses():
    from services.new_nature_scripture_context import (
        validate_new_nature_scripture_alignment,
    )

    evidence = [
        {
            "source_id": f"web:1-corinthians-16-{verse}",
            "metadata": {"scripture_reference": f"1 Corinthians 16:{verse}", "verified": False},
        }
        for verse in range(1, 4)
    ]

    matching = validate_new_nature_scripture_alignment(
        "1 Corinthians 16:1-3 explains the collection for the believers and Paul's instructions.",
        evidence,
    )
    assert matching["ok"] is True

    mismatched = validate_new_nature_scripture_alignment(
        "1 Thessalonians 5:17 calls believers to pray continually.",
        evidence,
    )
    assert mismatched["ok"] is False
    assert "1 Thessalonians 5:17" in mismatched["reason"]

    mixed = validate_new_nature_scripture_alignment(
        "1 Corinthians 16:1-3 teaches this point. 1 Thessalonians 5:17 is another example.",
        evidence,
    )
    assert mixed["ok"] is False
    assert mixed["unsupported_references"] == ["1 Thessalonians 5:17"]

    missing = validate_new_nature_scripture_alignment(
        "The passage explains the collection for the believers.",
        evidence,
    )
    assert missing["ok"] is False
    assert "explicitly identify" in missing["reason"]


def test_scheduled_new_nature_validation_rejects_a_mismatched_scripture_citation():
    import asyncio
    import pytest
    from workflows.post_workflow import ValidateContentStep
    from core.errors import AIValidationError

    brand = _new_nature_brand(style_category="devotional")
    evidence = [
        {
            "source_id": f"web:1-corinthians-16-{verse}",
            "metadata": {"scripture_reference": f"1 Corinthians 16:{verse}", "verified": False},
        }
        for verse in range(1, 4)
    ]
    context = {
        "brand": brand,
        "topic": "prayer for the week",
        "caption": "1 Thessalonians 5:17 calls believers to pray continually.",
        "knowledge_evidence": evidence,
    }

    with pytest.raises(AIValidationError, match="Scripture citation alignment failed"):
        asyncio.run(ValidateContentStep().async_run(context))


def test_publish_step_requires_new_nature_scripture_alignment_result():
    import asyncio
    import pytest
    from workflows.post_workflow import PublishStep, StepFailure

    brand = _new_nature_brand(style_category="devotional")
    step = PublishStep(registry=object(), brand=brand)

    with pytest.raises(StepFailure) as raised:
        asyncio.run(step.async_run({"topic": "prayer for the week", "caption": "A draft."}))
    assert raised.value.code == "new_nature_scripture_reference_mismatch"


def test_new_nature_scripture_search_ignores_weekly_scheduling_filler():
    from services.new_nature_scripture_context import _scripture_search_query_for_topic

    assert _scripture_search_query_for_topic("prayer for the week") == "prayer"
    assert _scripture_search_query_for_topic("prayer for peace this week") == "prayer for peace"
    assert _scripture_search_query_for_topic("daily prayer") == "prayer"
    assert _scripture_search_query_for_topic("faith for the week") == "faith"


def test_persisted_new_nature_devotional_style_uses_scripture_retrieval_fallback(monkeypatch):
    import asyncio
    import services.knowledge_base as knowledge_base
    from workflows.post_workflow import KnowledgeContextStep

    secret = "test-scripture-snapshot-secret"
    passage, _ = _promoted_scripture_entry(
        reference="John 3:16",
        content="For God so loved the world.",
        source_id="publisher-source:kjv:john-3:16",
    )
    search_calls = []

    class FallbackKnowledgeBase:
        def __init__(self, **_kwargs):
            pass

        async def initialize(self):
            return None

        async def find_scripture_entries_by_references(self, _references):
            return []

        async def search(self, topic, top_k=3, **_kwargs):
            search_calls.append({"topic": topic, "top_k": top_k})
            return [(passage, 0.9)]

    monkeypatch.setattr(knowledge_base, "KnowledgeBase", FallbackKnowledgeBase)
    monkeypatch.setenv("KDO_KB_SOURCE_SNAPSHOT_HMAC_SECRET", secret)
    brand = _new_nature_brand(
        style_category="devotional",
        workspace_id="workspace-new-nature",
    )
    step = KnowledgeContextStep(brand, knowledge_repo=object())

    async def no_recent_posts():
        return []

    monkeypatch.setattr(step, "_load_recent_posts", no_recent_posts)
    context = {"topic": "God's faithfulness and love"}
    evidence = asyncio.run(step.async_run(context))

    assert search_calls
    assert search_calls[-1] == {
        "topic": "God's faithfulness and love", "top_k": 20
    }
    assert len(evidence) == 1
    assert evidence[0]["source_id"] == "publisher-source:kjv:john-3:16"
    assert (
        "[source_id=publisher-source:kjv:john-3:16;verified=true]"
        in context["knowledge_context"]
    )


def test_knowledge_base_exact_scripture_lookup_uses_repository_without_full_index():
    import asyncio
    from services.knowledge_base import KnowledgeBase

    valid, _secret = _promoted_scripture_entry(
        reference="John 3:16",
        content="For God so loved the world.",
        source_id="publisher-source:john-3:16",
    )

    class ExactRepository:
        def __init__(self):
            self.args = None

        def find_scripture_entries_by_references(
            self, brand_id, workspace_id, references
        ):
            self.args = (brand_id, workspace_id, references)
            return [valid]

        def find_by_brand(self, *_args):
            raise AssertionError(
                "exact Scripture reference lookup must not rebuild the full index"
            )

    repository = ExactRepository()

    async def run():
        kb = KnowledgeBase(
            brand_id="brand-new-nature-test",
            workspace_id="workspace-new-nature",
            repository=repository,
        )
        return await kb.find_scripture_entries_by_references(
            ["John 3:16", "John 3:14", "John 3:16"]
        )

    found = asyncio.run(run())
    assert [entry.metadata["scripture_reference"] for entry in found] == [
        "John 3:16"
    ]
    assert repository.args == (
        "brand-new-nature-test",
        "workspace-new-nature",
        ["John 3:16", "John 3:14"],
    )



def test_new_nature_generic_topic_uses_bounded_scripture_candidates_without_full_index(monkeypatch):
    import asyncio
    import services.knowledge_base as knowledge_base
    from services.scripture_passage_evidence import normalize_scripture_reference
    from workflows.post_workflow import KnowledgeContextStep

    entries = [_new_nature_web_entry(verse=n) for n in (1, 2, 3)]

    class BoundedScriptureKnowledgeBase:
        def __init__(self, **_kwargs):
            self.search_terms = None

        async def initialize(self):
            raise AssertionError(
                "New Nature must not hydrate the full Scripture corpus into the local index"
            )

        async def search_scripture_passages(self, terms, top_k=250):
            self.search_terms = list(terms)
            assert top_k == 250
            assert "encouragement" in terms
            assert "hope" in terms or "comfort" in terms or "strength" in terms
            return [(entries[1], 0.95)]

        async def find_scripture_entries_by_references(self, references):
            wanted = {
                normalize_scripture_reference(reference)
                for reference in references
            }
            return [
                entry for entry in entries
                if normalize_scripture_reference(
                    entry.metadata["scripture_reference"]
                ) in wanted
            ]

    instances = []

    def factory(**kwargs):
        instance = BoundedScriptureKnowledgeBase(**kwargs)
        instances.append(instance)
        return instance

    monkeypatch.setattr(knowledge_base, "KnowledgeBase", factory)
    brand = SimpleNamespace(
        id="brand-new-nature-test",
        name="New Nature in Christ Community",
        slug="new-nature-in-christ-community",
        workspace_id="workspace-new-nature",
        style_category="devotional",
    )
    step = KnowledgeContextStep(brand, knowledge_repo=object())

    async def no_recent_posts():
        return []

    monkeypatch.setattr(step, "_load_recent_posts", no_recent_posts)
    context = {"topic": "morning encouragement"}

    evidence = asyncio.run(step.async_run(context))

    assert len(evidence) == 3
    assert context["scripture_context_status"]["passage_reference"] == "John 3:1-3"
    assert context["scripture_context_status"]["verified"] is False
    assert all(item["verified"] is False for item in evidence)
    assert instances[0].search_terms
    assert ";verified=true]" not in context["knowledge_context"]


def test_knowledge_base_bounded_scripture_search_does_not_initialize_full_index():
    import asyncio
    from services.knowledge_base import KnowledgeBase

    entry = SimpleNamespace(
        id="web-hope",
        workspace_id="workspace-new-nature",
        brand_id="brand-new-nature-test",
        doc_type="bible_passage_text",
        content="The Lord is our refuge and strength, a help in trouble.",
        metadata={
            "source_type": "bible_passage_text",
            "scripture_reference": "Psalm 46:1",
        },
    )

    class Repository:
        def __init__(self):
            self.arguments = None

        def find_scripture_entries_by_terms(self, brand_id, workspace_id, terms, limit):
            self.arguments = (brand_id, workspace_id, terms, limit)
            return [entry]

        def find_by_brand(self, *_args):
            raise AssertionError("bounded Scripture search must not hydrate the full brand index")

    repository = Repository()
    kb = KnowledgeBase(
        brand_id="brand-new-nature-test",
        workspace_id="workspace-new-nature",
        repository=repository,
    )

    results = asyncio.run(kb.search_scripture_passages(["strength", "hope"], top_k=40))

    assert [item[0].id for item in results] == ["web-hope"]
    assert repository.arguments == (
        "brand-new-nature-test",
        "workspace-new-nature",
        ["strength", "hope"],
        40,
    )



def test_new_nature_caption_repair_revalidates_scripture_after_each_attempt(monkeypatch):
    import asyncio
    import services.content_evidence as content_evidence
    from models.media_artifact import MediaArtifact
    from workflows.post_workflow import GenerateContentStep

    monkeypatch.setattr(
        content_evidence,
        "validate_editorial_specificity",
        lambda _caption: (True, "ok"),
    )
    monkeypatch.setattr(
        content_evidence,
        "validate_caption_evidence",
        lambda _caption, _sources: (True, "ok", ["web-john-3-1"]),
    )

    class PromptBuilder:
        last_used_axis = None

        def build_post_prompt(self, **_kwargs):
            return "Grounded New Nature prompt with the supplied WEB passage."

    class Engine:
        def __init__(self):
            self.calls = 0
            self.prompts = []

        async def generate_post(self, **kwargs):
            self.calls += 1
            self.prompts.append(kwargs["base_prompt"])
            captions = {
                1: "Psalm 66:4 describes praise among the nations.",
                2: "Ephesians 1:11 describes an inheritance in Christ.",
                3: "John 3:1-3 describes Jesus teaching Nicodemus about new birth.",
            }
            return {
                "caption": captions[self.calls],
                "publishable": True,
                "image_bytes": None,
                "media_artifact": MediaArtifact.no_media(),
            }

    brand = _new_nature_brand(workspace_id="workspace-new-nature")
    engine = Engine()
    step = GenerateContentStep(
        content_engine=engine,
        brand=brand,
        ai_profile=SimpleNamespace(
            build_system_prompt=lambda **_kwargs: "New Nature profile."
        ),
        prompt_builder=PromptBuilder(),
    )

    async def no_axis():
        return None

    async def no_themes():
        return {}

    monkeypatch.setattr(step, "_fetch_last_used_axis", no_axis)
    monkeypatch.setattr(step, "_warm_theme_cache", no_themes)

    evidence = [
        {
            "source_id": f"web-john-3-{verse}",
            "text": f"WEB source text for John 3:{verse}.",
            "metadata": {
                "scripture_reference": f"John 3:{verse}",
                "verified": False,
            },
            "verified": False,
        }
        for verse in range(1, 4)
    ]
    context = {
        "topic": "John 3:1-3 — new birth in Christ",
        "knowledge_context": "Supplied WEB passage John 3:1-3.",
        "knowledge_evidence": evidence,
        "platform": "facebook",
    }

    result = asyncio.run(step.async_run(context))

    assert engine.calls == 3
    assert all(
        "NEW NATURE SCRIPTURE ALIGNMENT REPAIR — MANDATORY" in prompt
        for prompt in engine.prompts[1:]
    )
    assert result["publishable"] is True
    assert context["scripture_reference_alignment"]["ok"] is True
    assert context["scripture_reference_alignment"]["caption_references"] == [
        "John 3:1-3"
    ]


def test_scripture_topic_ranking_rewards_specific_final_concept_and_full_topic_coverage():
    import asyncio
    from services.knowledge_base import KnowledgeBase
    from services.new_nature_scripture_context import (
        _scripture_primary_term_groups_for_topic,
        _scripture_search_terms_for_topic,
    )

    peace_only = SimpleNamespace(
        id="peace-only",
        brand_id="brand-new-nature-test",
        workspace_id="workspace-new-nature",
        doc_type="bible_passage_text",
        content="The Lord gave Solomon peace from all his enemies.",
        metadata={"source_type": "bible_passage_text", "source_id": "web:peace"},
    )
    stillness_only = SimpleNamespace(
        id="stillness-only",
        brand_id="brand-new-nature-test",
        workspace_id="workspace-new-nature",
        doc_type="bible_passage_text",
        content="Be still, and know that I am God.",
        metadata={"source_type": "bible_passage_text", "source_id": "web:still"},
    )
    full_topic = SimpleNamespace(
        id="full-topic",
        brand_id="brand-new-nature-test",
        workspace_id="workspace-new-nature",
        doc_type="bible_passage_text",
        content="Be quiet and trust the Lord; his peace remains.",
        metadata={"source_type": "bible_passage_text", "source_id": "web:full"},
    )

    class Repository:
        def find_scripture_entries_by_terms(self, *_args):
            return [peace_only, stillness_only, full_topic]

    async def run():
        kb = KnowledgeBase(
            brand_id="brand-new-nature-test",
            workspace_id="workspace-new-nature",
            repository=Repository(),
        )
        topic = "peace in stillness"
        return await kb.search_scripture_passages(
            _scripture_search_terms_for_topic(topic),
            top_k=10,
            primary_term_groups=_scripture_primary_term_groups_for_topic(topic),
        )

    ranked = asyncio.run(run())
    assert ranked[0][0].id == "full-topic"
    assert ranked[0][1] > ranked[1][1]


def test_new_nature_generation_prompt_requires_exact_retrieved_primary_passage():
    from workflows.post_workflow import _new_nature_primary_passage_instruction

    context = {
        "scripture_context_status": {
            "retrieval_gate": "lightweight_web",
            "passage_reference": "Psalm 46:1-3",
        },
        "knowledge_evidence": [
            {
                "metadata": {"scripture_reference": f"Psalm 46:{verse}"}
            }
            for verse in range(1, 4)
        ],
    }

    instruction = _new_nature_primary_passage_instruction(context)
    assert "The retrieved primary passage for this post is exactly: Psalm 46:1-3." in instruction
    assert "Include the exact citation ‘Psalm 46:1-3’ in the caption itself" in instruction

    context["knowledge_evidence"] = [
        {"metadata": {"scripture_reference": "Psalm 46:1"}}
    ]
    assert _new_nature_primary_passage_instruction(context) == ""
