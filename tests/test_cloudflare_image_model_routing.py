"""Contract tests for Cloudflare image model routing (no provider calls)."""

from services.cloudflare_image import MODELS, MODEL_PROFILES, resolve_model_order


def test_balanced_profile_prefers_klein_then_cheap_fallbacks():
    assert resolve_model_order(profile="balanced") == [
        MODELS["flux_2_klein_9b"],
        MODELS["flux_schnell"],
        MODELS["sdxl_lightning"],
        MODELS["sdxl_base"],
    ]


def test_premium_profile_prefers_flux2_dev():
    order = resolve_model_order(profile="premium")
    assert order[0] == MODELS["flux_2_dev"]
    assert order[1] == MODELS["flux_2_klein_9b"]
    assert MODELS["flux_schnell"] in order


def test_poster_profile_prefers_phoenix():
    order = resolve_model_order(profile="poster")
    assert order[0] == MODELS["phoenix"]
    assert MODELS["flux_schnell"] in order


def test_explicit_model_overrides_profile():
    assert resolve_model_order(model="flux_schnell", profile="premium") == [
        MODELS["flux_schnell"]
    ]


def test_unknown_profile_fails_back_to_balanced():
    assert resolve_model_order(profile="not-a-real-profile") == MODEL_PROFILES["balanced"]
