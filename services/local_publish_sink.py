"""Non-delivering local publish sink for KDO simulations.

This is the *provider transport* only. It never opens a socket, never imports a
social SDK, and never reads a real credential. It returns a synthetic provider
object id so the governed publish pipeline can produce a durable receipt and the
outbox can observe a terminal ``published`` state without any external side
effect.

It replaces ONLY the provider call. Every governance layer above it (publish
authorization, Action Kernel, execution ledger, outbox receipt contract) still
runs unchanged. Using the sink is therefore safe: it cannot deliver a post.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Optional

from plugins.base import Plugin

SINK_PLATFORM = "facebook"
SINK_PREFIX = "local-sink-"
SINK_MODE = "local_sink"


@dataclass
class SinkCall:
    platform: str
    content: str
    idempotency_key: Optional[str]
    image_url: Optional[str]
    post_id: str


@dataclass
class LocalPublishSink(Plugin):
    """A publish plugin that records calls in memory and delivers nothing."""

    platform: str = SINK_PLATFORM
    calls: list[SinkCall] = field(default_factory=list)
    network_calls: int = 0

    @property
    def name(self) -> str:  # type: ignore[override]
        return self.platform

    def start(self) -> None:  # pragma: no cover - trivial
        return None

    def stop(self) -> None:  # pragma: no cover - trivial
        return None

    def publish(self, content: str, image_url: Optional[str] = None, **kwargs: Any) -> dict[str, Any]:
        # Deliberately the whole method: build a synthetic receipt, no I/O.
        idempotency_key = kwargs.get("idempotency_key")
        if idempotency_key:
            # Deterministic per key so a replay is the same object, never a
            # second "publication". Real providers are idempotent per key too.
            digest = hashlib.sha256(
                f"kdo-local-sink:{idempotency_key}".encode("utf-8")
            ).hexdigest()[:32]
            post_id = f"{SINK_PREFIX}{digest}"
        else:
            post_id = f"{SINK_PREFIX}{uuid.uuid4().hex}"
        self.calls.append(
            SinkCall(
                platform=self.platform,
                content=content,
                idempotency_key=idempotency_key,
                image_url=image_url,
                post_id=post_id,
            )
        )
        return {
            "ok": True,
            "post_id": post_id,
            "platform_post_id": post_id,
            "outcome": "succeeded",
            "page_id": "local-sink-page",
            "account_id": "local-sink-account",
            # Explicit simulation labels: never a live production publication.
            "mode": SINK_MODE,
            "provider": SINK_MODE,
            "simulated": True,
            "is_real_publication": False,
        }

    def health(self) -> dict[str, Any]:
        return {"ok": True, "platform": self.platform, "mode": "local_sink"}


def build_local_sink_container(*, platform: str = SINK_PLATFORM) -> SimpleNamespace:
    """Return a minimal container exposing only the local sink as a connector.

    Shape matches what ``domain.publishing.canonical_pipeline._connector_execute``
    reads: ``social_plugins`` / ``industry_plugins`` mappings and an optional
    ``try_resolve``. There is intentionally no ``supabase_service`` and no real
    plugin registry, so the sink can never be swapped for a live connector.
    """
    sink = LocalPublishSink(platform=platform)
    container = SimpleNamespace(
        social_plugins={platform: sink},
        industry_plugins={},
        supabase_service=None,
        try_resolve=lambda _iface: None,
    )
    container.local_sink = sink  # type: ignore[attr-defined]
    return container
