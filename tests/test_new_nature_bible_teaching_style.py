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
            return None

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
        workspace_id="workspace-new-nature",
        style_category="bible_teaching",
    )
    step = KnowledgeContextStep(brand, knowledge_repo=object())

    async def no_recent_posts():
        return []

    monkeypatch.setattr(step, "_load_recent_posts", no_recent_posts)
    context = {"topic": "John 3:1-8 — Jesus teaches Nicodemus about new birth"}

    evidence = asyncio.run(step.async_run(context))

    assert evidence == []
    assert ";verified=true]" not in context["knowledge_context"]
    assert ";verified=false]" in context["knowledge_context"]
    assert "source_type=devotional_commentary" in context["knowledge_context"]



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
