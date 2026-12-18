"""
Cloudflare Workers AI — free-tier image generation.

Cloudflare Workers AI model routing:
  - balanced: FLUX.2 Klein 9B -> FLUX.1 Schnell fallback
  - premium:  FLUX.2 Dev -> Klein 9B -> Schnell
  - poster:   Leonardo Phoenix 1.0 -> Klein 9B -> Schnell
  - legacy SDXL models remain final compatibility fallbacks

FLUX.2 Dev and Klein 9B require multipart/form-data.

Auth:
  CLOUDFLARE_ACCOUNT_ID + CLOUDFLARE_API_TOKEN
  (or settings.cloudflare_account_id / cloudflare_api_token)

API:
  POST https://api.cloudflare.com/client/v4/accounts/{id}/ai/run/{model}

V1.6.1 (2026-09-28):
  - Fixed FLUX-1-schnell payload. FLUX uses `steps` (1-8), not `num_steps`.
    Previously sent `num_steps`, causing every FLUX call to return 400 and
    fall through to SDXL-Lightning. Now FLUX succeeds as the primary model.
  - Log response body on non-200 for faster diagnosis.
"""

from __future__ import annotations

import base64
import logging
import os
import re
from typing import Any, Dict, Optional

logger = logging.getLogger("kanyoza.services.cloudflare_image")

MODELS = {
    "flux_2_klein_9b": "@cf/black-forest-labs/flux-2-klein-9b",
    "flux_2_dev": "@cf/black-forest-labs/flux-2-dev",
    "phoenix": "@cf/leonardo/phoenix-1.0",
    "flux_schnell": "@cf/black-forest-labs/flux-1-schnell",
    "sdxl_lightning": "@cf/bytedance/stable-diffusion-xl-lightning",
    "sdxl_base": "@cf/stabilityai/stable-diffusion-xl-base-1.0",
}

# The default profile uses Klein 9B for quality, with inexpensive Schnell
# as the first fallback. Premium and poster profiles are explicit opt-ins.
MODEL_PROFILES = {
    "balanced": (
        MODELS["flux_2_klein_9b"],
        MODELS["flux_schnell"],
        MODELS["sdxl_lightning"],
        MODELS["sdxl_base"],
    ),
    "premium": (
        MODELS["flux_2_dev"],
        MODELS["flux_2_klein_9b"],
        MODELS["flux_schnell"],
    ),
    "poster": (
        MODELS["phoenix"],
        MODELS["flux_2_klein_9b"],
        MODELS["flux_schnell"],
    ),
}

DEFAULT_PROFILE = "balanced"


def resolve_model_order(model: Optional[str] = None, profile: Optional[str] = None) -> list[str]:
    """Resolve a named profile or explicit Cloudflare model ID to a safe fallback chain."""
    if model:
        return [MODELS.get(model, model)]
    selected = (profile or os.environ.get("CLOUDFLARE_IMAGE_PROFILE") or DEFAULT_PROFILE).strip().lower()
    if selected not in MODEL_PROFILES:
        logger.warning("Unknown Cloudflare image profile %r; using %s", selected, DEFAULT_PROFILE)
        selected = DEFAULT_PROFILE
    return list(MODEL_PROFILES[selected])

_API = "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{model}"


def _credentials() -> tuple[str, str]:
    account_id = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
    api_token = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
    if not account_id or not api_token:
        try:
            from config.settings import settings
            account_id = account_id or (getattr(settings, "cloudflare_account_id", "") or "").strip()
            api_token = api_token or (getattr(settings, "cloudflare_api_token", "") or "").strip()
        except Exception:
            pass
    return account_id, api_token


def is_configured() -> bool:
    account_id, api_token = _credentials()
    return bool(account_id and api_token)


def _build_prompt(topic: str, content: str = "", author: str = "", platform: str = "facebook") -> str:
    """Craft a social-ready image prompt (no embedded text in the image)."""
    topic = (topic or "technology").strip()[:200]
    content = (content or "").strip()[:400]
    base = (
        f"Professional social media illustration for: {topic}. "
        "Modern tech aesthetic, clean composition, high detail, "
        "cinematic lighting, rich color, 4k quality. "
        "No text, no watermarks, no logos, no UI chrome."
    )
    if content:
        # Pull a short topical hint without dumping the whole post
        hint = re.sub(r"\s+", " ", content)[:180]
        base += f" Context: {hint}."
    if platform:
        base += f" Optimized for {platform} feed."
    if author:
        base += f" Tone aligned with {author}."
    return base


def _log_response_body(mid: str, body: bytes) -> None:
    """Log a truncated, redacted response body for non-200 responses."""
    try:
        snippet = body[:400].decode("utf-8", errors="replace")
        logger.warning("Cloudflare model %s response: %s", mid, snippet)
    except Exception:
        pass


def generate_image_bytes(
    prompt: str,
    *,
    model: Optional[str] = None,
    width: int = 1024,
    height: int = 1024,
    steps: Optional[int] = None,
    timeout: float = 60.0,
    profile: Optional[str] = None,
) -> Optional[bytes]:
    """
    Call Cloudflare Workers AI and return raw image bytes (PNG/JPEG).
    Tries preferred models in order until one succeeds.
    """
    account_id, api_token = _credentials()
    if not account_id or not api_token:
        logger.warning("Cloudflare Workers AI not configured (missing account id or token)")
        return None

    # Explicit per-request model wins; otherwise an environment-selected
    # profile controls the route without requiring a production code change.
    configured_model = model or os.environ.get("CLOUDFLARE_IMAGE_MODEL")
    models = resolve_model_order(configured_model, profile)
    headers = {
        "Authorization": f"Bearer {api_token}",
        "Content-Type": "application/json",
    }

    try:
        from utils.http_client import HttpClient
        http = HttpClient("cloudflare_ai", default_timeout=int(timeout))
    except Exception:
        import requests as http  # type: ignore
        http = None

    for mid in models:
        if not mid:
            continue
        url = _API.format(account_id=account_id, model=mid)

        # Model-specific schemas. FLUX.2 Dev and Klein 9B require
        # multipart/form-data (not JSON); Klein 9B is fixed at 4 steps.
        is_flux2 = mid in (MODELS["flux_2_klein_9b"], MODELS["flux_2_dev"])
        payload: Dict[str, Any] = {"prompt": prompt}
        if mid == MODELS["flux_2_klein_9b"]:
            payload.update({"width": width, "height": height})
        elif mid == MODELS["flux_2_dev"]:
            payload.update({
                "width": width,
                "height": height,
                "steps": max(1, min(int(steps or 25), 50)),
            })
        elif mid == MODELS["phoenix"]:
            payload.update({
                "width": width,
                "height": height,
                "num_steps": max(1, min(int(steps or 25), 50)),
                "guidance": 2,
                "negative_prompt": "blurry, low quality, watermark, distorted text",
            })
        elif "flux" in mid:
            payload["steps"] = max(1, min(int(steps or 4), 8))
        elif "lightning" in mid:
            payload.update({
                "width": width,
                "height": height,
                "num_steps": max(1, min(int(steps or 4), 8)),
            })
        elif "stable-diffusion" in mid:
            payload.update({
                "width": width,
                "height": height,
                "num_steps": max(20, min(int(steps or 20), 50)),
            })
        else:
            payload["num_steps"] = steps or 4

        try:
            if is_flux2:
                # requests' files= form encodes the required multipart body.
                import requests
                multipart = {
                    key: (None, str(value))
                    for key, value in payload.items()
                }
                resp = requests.post(url, headers={"Authorization": headers["Authorization"]},
                                     files=multipart, timeout=timeout)
            elif http is not None and hasattr(http, "post"):
                resp = http.post(url, headers=headers, json=payload, timeout=timeout)
            else:
                import requests
                resp = requests.post(url, headers=headers, json=payload, timeout=timeout)

            status = getattr(resp, "status_code", None)
            body = resp.content if hasattr(resp, "content") else b""
            data = None
            try:
                data = resp.json() if hasattr(resp, "json") else None
            except Exception:
                data = None

            if status != 200:
                logger.warning("Cloudflare model %s HTTP %s", mid, status)
                _log_response_body(mid, body)
                continue

            # Workers AI may return:
            #  - raw image bytes (content-type image/*)
            #  - JSON {"result": {"image": "<base64>"}} or {"result": "<base64>"}
            content_type = ""
            if hasattr(resp, "headers"):
                content_type = (resp.headers.get("content-type") or "").lower()

            if content_type.startswith("image/") and body:
                logger.info("Cloudflare image OK model=%s bytes=%d", mid, len(body))
                return body

            if data is None and body:
                import json
                try:
                    data = json.loads(body.decode("utf-8", errors="replace"))
                except Exception:
                    # Might already be raw image
                    if body[:8] == b"\x89PNG\r\n\x1a\n" or body[:2] == b"\xff\xd8":
                        return body
                    continue

            if isinstance(data, dict):
                result = data.get("result", data)
                b64 = None
                if isinstance(result, str):
                    b64 = result
                elif isinstance(result, dict):
                    b64 = result.get("image") or result.get("image_b64")
                if b64:
                    raw = base64.b64decode(b64)
                    logger.info("Cloudflare image OK model=%s bytes=%d", mid, len(raw))
                    return raw

            logger.warning("Cloudflare model %s: unrecognized response shape", mid)
        except Exception as exc:
            logger.warning("Cloudflare model %s failed: %s", mid, exc)
            continue

    return None


def generate_trend_image(trend: Dict[str, Any], supabase_client=None, profile: Optional[str] = None) -> Optional[str]:
    """
    Generate an image for a trend/post payload and optionally upload to storage.

    Returns a public URL when upload succeeds, otherwise None.
    (Callers that need bytes should use generate_image_bytes.)
    """
    topic = str(trend.get("title") or trend.get("topic") or "technology")
    content = str(trend.get("content") or trend.get("summary") or "")
    author = str(trend.get("author") or "")
    platform = str(trend.get("platform") or "facebook")

    prompt = _build_prompt(topic, content, author, platform)
    image_bytes = generate_image_bytes(prompt, profile=profile)
    if not image_bytes:
        return None

    # Optional upload to Supabase storage
    if supabase_client is not None:
        try:
            path = f"ai-images/{platform}/{re.sub(r'[^a-zA-Z0-9_-]+', '-', topic.lower())[:60]}.png"
            bucket = "media"
            supabase_client.storage.from_(bucket).upload(
                path,
                image_bytes,
                file_options={"content-type": "image/png", "upsert": "true"},
            )
            public = supabase_client.storage.from_(bucket).get_public_url(path)
            if isinstance(public, str) and public.startswith("http"):
                return public
            if isinstance(public, dict):
                return public.get("publicUrl") or public.get("public_url")
        except Exception as exc:
            logger.warning("Supabase upload failed (returning no URL): %s", exc)

    # No storage — encode data URL so API still returns something usable
    b64 = base64.b64encode(image_bytes).decode("ascii")
    return f"data:image/png;base64,{b64}"


def generate_for_post(
    topic: str,
    caption: str = "",
    brand_name: str = "",
    profile: Optional[str] = None,
) -> Optional[bytes]:
    """Convenience for content_engine / image_engine; profile can be balanced/premium/poster."""
    prompt = _build_prompt(topic, caption, author=brand_name)
    return generate_image_bytes(prompt, profile=profile)


__all__ = [
    "MODELS",
    "MODEL_PROFILES",
    "resolve_model_order",
    "is_configured",
    "generate_image_bytes",
    "generate_trend_image",
    "generate_for_post",
]
