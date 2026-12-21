from types import SimpleNamespace

from services.prompt_builder import (
    PromptBuilder,
    StyleRegistry,
    is_ships_and_shrugs_brand,
    resolve_spec_for_style,
)


def _ships_brand(**overrides):
    values = {
        "id": "brand-ships-test",
        "workspace_id": "platform",
        "name": "Ships & Shrugs",
        "slug": "ships-and-shrugs",
        "tone": "technical",
        "language": "en",
        "audience_description": (
            "Software engineers, SREs and infrastructure practitioners"
        ),
        "style_category": "professional",
        "custom_style_guide": None,
        "hashtags": None,
        "platform": "facebook",
        "topic_axes": {},
    }
    values.update(overrides)
    return SimpleNamespace(**values)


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
        "custom_style_guide": None,
        "hashtags": None,
        "platform": "facebook",
        "topic_axes": {},
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _profile():
    return SimpleNamespace(build_system_prompt=lambda **_kwargs: "Test system profile.")


def _guide_for_ships():
    return StyleRegistry().guide_for_brand(_ships_brand())


def _flat_guide_for_ships():
    return " ".join(_guide_for_ships().split())


def test_ships_and_shrugs_identity_overrides_shared_professional_style():
    brand = _ships_brand()
    registry = StyleRegistry()

    assert is_ships_and_shrugs_brand(brand)
    assert registry.infer_style_for(brand) == "ships_and_shrugs"

    guide, source = registry.resolve_for_brand(brand)

    assert source == "registry:ships_and_shrugs"
    assert "SHIPS & SHRUGS — ENGINEERING SHORT-FORM" in guide
    # The identity override is runtime-only; the persisted row is untouched.
    assert brand.style_category == "professional"


def test_ships_and_shrugs_guide_contains_the_editorial_shape():
    guide = _guide_for_ships()

    assert "Hook or scenario" in guide
    assert "Mechanism:" in guide
    assert "Production implication:" in guide
    assert "Trade-off or failure mode:" in guide
    assert "Takeaway:" in guide


def test_ships_and_shrugs_guide_keeps_posts_genuinely_short_form():
    guide = _flat_guide_for_ships()

    assert "3-5 short paragraphs, roughly 80-180 words" in guide
    assert "Do not expand it into an article" in guide
    assert "Do not force a question" in guide


def test_ships_and_shrugs_guide_forbids_fabricated_metrics_and_experience():
    guide = _flat_guide_for_ships()

    assert "A conceptual explanation from the retrieved material is enough." in guide
    assert "Do not invent metrics, benchmarks, incidents, production experience" in guide
    assert "If a number or empirical claim is not in a verified source" in guide
    assert "Do not present a specific incident, outage, or first-person anecdote" in guide
    assert (
        "A general production implication about how the mechanism behaves is fine."
        in guide
    )


def test_ships_and_shrugs_consensus_guidance_is_precise_without_overclaiming():
    guide = _flat_guide_for_ships()

    assert "name the protocol" in guide
    assert (
        "For example, Raft uses leader election, a replicated log, and "
        "quorum-based commitment"
    ) in guide
    assert (
        "a network partition can delay or reject writes rather than allow "
        "conflicting decisions"
    ) in guide
    assert "Do not claim that every consensus protocol behaves identically" in guide
    assert (
        "do not claim that Raft always guarantees every node is in agreement "
        "at every moment"
    ) in guide


def test_ships_and_shrugs_prompt_receives_the_dedicated_style():
    prompt = PromptBuilder().build_post_prompt(
        brand=_ships_brand(),
        ai_profile=_profile(),
        topic="Leader election and quorum commits across a partitioned network",
        knowledge_context=(
            "A reference explanation of Raft leader election, replicated logs, "
            "and quorum-based commitment."
        ),
        platform="facebook",
    )

    assert "SHIPS & SHRUGS — ENGINEERING SHORT-FORM" in prompt
    assert "Hook or scenario" in prompt
    assert "Do not invent metrics" in prompt
    assert "OUTPUT FORMAT" in prompt
    assert "LENGTH BUDGET" in prompt
    assert "BALANCED BIBLE TEACHING AND DEVOTIONAL REFLECTION" not in prompt
    assert "BIBLE-TEACHING FACEBOOK FORMAT" not in prompt
    assert "NEW NATURE SCRIPTURE REFERENCE LOCK" not in prompt


def test_new_nature_prompt_does_not_inherit_ships_and_shrugs_style():
    prompt = PromptBuilder().build_post_prompt(
        brand=_new_nature_brand(),
        ai_profile=_profile(),
        topic="John 3:1-8 — Jesus teaches Nicodemus about new birth",
        knowledge_context="[source_id=test;verified=false]\nJohn 3:1-8 verse text.",
        platform="facebook",
    )

    assert "BALANCED BIBLE TEACHING AND DEVOTIONAL REFLECTION" in prompt
    assert "SHIPS & SHRUGS — ENGINEERING SHORT-FORM" not in prompt
    assert "Hook or scenario" not in prompt


def test_other_professional_brands_keep_the_generic_professional_guide():
    brand = _ships_brand(
        id="brand-other",
        name="Another Engineering Brand",
        slug="another-engineering-brand",
    )
    registry = StyleRegistry()

    assert not is_ships_and_shrugs_brand(brand)
    assert registry.infer_style_for(brand) == "professional"

    guide, source = registry.resolve_for_brand(brand)

    assert source == "registry:professional"
    assert "Content Style: PROFESSIONAL ANALYSIS" in guide
    assert "SHIPS & SHRUGS — ENGINEERING SHORT-FORM" not in guide


def test_ships_and_shrugs_custom_guide_is_preserved_with_editorial_structure():
    brand = _ships_brand(
        custom_style_guide="Keep the existing anti-repetition rule.",
    )

    guide, source = StyleRegistry().resolve_for_brand(brand)

    assert source == "registry:ships_and_shrugs+custom"
    assert "SHIPS & SHRUGS — ENGINEERING SHORT-FORM" in guide
    assert "Keep the existing anti-repetition rule." in guide


def test_ships_and_shrugs_style_does_not_change_facebook_format_bounds():
    spec = resolve_spec_for_style("facebook", "registry:ships_and_shrugs")

    assert (spec.min_words, spec.max_words) == (80, 220)
    assert "BIBLE-TEACHING FACEBOOK FORMAT" not in spec.contract


def test_ships_and_shrugs_keeps_the_standard_short_form_token_budget():
    from services.content_engine import ContentEngine

    assert ContentEngine._max_output_tokens(_ships_brand()) == 400


def test_ships_and_shrugs_identity_requires_the_stable_slug_and_name():
    assert is_ships_and_shrugs_brand(_ships_brand())
    assert is_ships_and_shrugs_brand(
        _ships_brand(name="  SHIPS & SHRUGS  ", slug=" Ships-And-Shrugs ")
    )
    assert not is_ships_and_shrugs_brand(_ships_brand(name="Ships and Shrugs"))
    assert not is_ships_and_shrugs_brand(_ships_brand(slug="ships-shrugs"))
