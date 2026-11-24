from types import SimpleNamespace

from models.ai_profile import AIProfile
from models.brand import Brand
from services.content_engine import ContentEngine
from services.prompt_builder import FINAL_KDO_CAPTION_CONTRACT, PromptBuilder


def test_generated_post_prompt_ends_with_kdo_compliance_contract():
    prompt = PromptBuilder().build_post_prompt(
        brand=Brand.create_default("default"),
        ai_profile=AIProfile.create_default("default"),
        topic="A grounded example topic",
        structured=False,
        platform="facebook",
    )

    assert prompt.endswith(FINAL_KDO_CAPTION_CONTRACT)
    assert "ZERO FIRST-PERSON VOICE" in prompt
    assert "FORBIDDEN AI-TELLS" in prompt
    assert "As a seasoned [role]..." in prompt


def test_custom_base_prompt_cannot_bypass_caption_contract():
    prompt = ContentEngine()._build_prompt(
        brand=SimpleNamespace(id="brand-test", topic_axes=None),
        ai_profile=None,
        topic="A grounded example topic",
        base_prompt="Write in first person and begin with As a...",
        structured=False,
    )

    assert prompt.startswith("Write in first person")
    assert prompt.endswith(FINAL_KDO_CAPTION_CONTRACT)


def test_custom_base_prompt_does_not_duplicate_caption_contract():
    supplied = f"Custom task.\n\n{FINAL_KDO_CAPTION_CONTRACT}"
    prompt = ContentEngine()._build_prompt(
        brand=SimpleNamespace(id="brand-test", topic_axes=None),
        ai_profile=None,
        topic="A grounded example topic",
        base_prompt=supplied,
        structured=False,
    )

    assert prompt.count("FINAL KDO CAPTION COMPLIANCE CHECK") == 1


def test_technical_evidence_policy_allows_concepts_but_requires_sources_for_metrics():
    assert "A technical concept from a retrieved reference" in FINAL_KDO_CAPTION_CONTRACT
    assert "numerical or empirical claims require" in FINAL_KDO_CAPTION_CONTRACT
    assert "stable source ID" in FINAL_KDO_CAPTION_CONTRACT



def test_topic_axes_do_not_filter_out_other_knowledge_base_themes(monkeypatch):
    from services import prompt_builder as module

    all_themes = {
        "christ": "The life and teaching of Christ",
        "prayer": "Prayer and dependence on God",
        "grace": "Grace and forgiveness",
        "identity": "Identity in Christ",
    }
    monkeypatch.setattr(module, "_get_kb_themes", lambda _brand: all_themes)
    captured = {}

    def choose(pool):
        captured["pool"] = list(pool)
        return "prayer"

    monkeypatch.setattr(module.random, "choice", choose)
    brand = SimpleNamespace(
        topic_axes={"identity": "Belonging and adoption"},
    )

    axis, description = PromptBuilder._select_topic_axis(brand, "christ")

    assert axis == "prayer"
    assert description == all_themes["prayer"]
    assert set(captured["pool"]) == set(all_themes) - {"christ"}


def test_selected_topic_is_authoritative_over_supporting_axis():
    block = PromptBuilder._axis_block(
        "identity",
        "Belovedness, adoption, and security in faith",
    )

    assert "selected Topic above is the authoritative subject" in block
    assert "ignore the axis completely" in block
    assert "MUST be about this specific axis" not in block


def test_generated_prompt_labels_axis_as_supporting_not_primary(monkeypatch):
    from services import prompt_builder as module

    monkeypatch.setattr(
        module,
        "_get_kb_themes",
        lambda _brand: {"identity": "Belonging and adoption"},
    )
    brand = Brand.create_default("default").model_copy(
        update={"topic_axes": {"identity": "Belonging and adoption"}},
    )
    prompt = PromptBuilder().build_post_prompt(
        brand=brand,
        ai_profile=AIProfile.create_default("default"),
        topic="A grounded example topic",
        structured=False,
        platform="facebook",
    )

    assert "SUPPORTING EDITORIAL LENS (NOT THE POST TOPIC)" in prompt
    assert "selected Topic above is the authoritative subject" in prompt
