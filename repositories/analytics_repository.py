from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

from repositories.base import Repository

logger = logging.getLogger(__name__)


class AnalyticsRepository(Repository[dict]):
    """Persists analytics events (posts published, messages handled, etc.)."""

    TABLE = "analytics_events"

    def __init__(self) -> None:
        self._buffer: list[dict] = []
        self._client = None

    def _get_client(self):
        if self._client is None:
            try:
                from services.supabase import get_service_client_from_settings
                self._client = get_service_client_from_settings()
            except Exception as e:
                logger.warning("Failed to get Supabase client: %s", e)
        return self._client

    def check_storage(self) -> bool:
        """Perform a read-only probe of the analytics table; never writes test rows."""
        client = self._get_client()
        if client is None:
            return False
        try:
            client.table(self.TABLE).select("event,topic,platform,post_id,workspace_id,recorded_at,metadata").limit(1).execute()
            return True
        except Exception:
            logger.warning("Analytics storage health probe failed")
            return False

    def find_by_id(
        self, record_id: str, *, workspace_id: str | None = None,
    ) -> Optional[dict]:
        if workspace_id is not None and not str(workspace_id).strip():
            raise ValueError("workspace_id must be a concrete value when supplied")
        client = self._get_client()
        if client is None:
            return next((
                row for row in self._buffer
                if row.get("id") == record_id
                and (workspace_id is None or row.get("workspace_id") == workspace_id)
            ), None)
        try:
            query = client.table(self.TABLE).select("*").eq("id", record_id)
            if workspace_id is not None:
                query = query.eq("workspace_id", workspace_id)
            result = query.maybe_single().execute()
            row = result.data if result else None
            if workspace_id is not None and row and row.get("workspace_id") != workspace_id:
                return None
            return row
        except Exception as e:
            logger.error("Failed to find analytics event %s: %s", record_id, e)
            return None

    def save(self, entity: dict) -> dict:
        entity.setdefault("recorded_at", datetime.now(timezone.utc).isoformat())
        self._buffer.append(entity)

        client = self._get_client()
        if client is None:
            return entity

        # Keep writes aligned with the deployed analytics_events schema.
        # Event-specific fields without dedicated columns remain in metadata.
        row = {
            "event": str(entity.get("event") or "unknown"),
            "topic": entity.get("topic"),
            "platform": entity.get("platform"),
            "post_id": entity.get("post_id"),
            "workspace_id": entity.get("workspace_id"),
            "recorded_at": entity.get("recorded_at"),
            "metadata": {
                **(entity.get("metadata") if isinstance(entity.get("metadata"), dict) else {}),
                **{
                    key: value
                    for key, value in entity.items()
                    if key not in {
                        "event", "topic", "platform", "post_id",
                        "workspace_id", "recorded_at", "metadata",
                    }
                },
            },
        }
        try:
            client.table(self.TABLE).insert(row).execute()
        except Exception as e:
            logger.error("Failed to save analytics event: %s", e)
        return entity

    def delete(self, record_id: str, *, workspace_id: str | None = None) -> bool:
        if workspace_id is not None and not str(workspace_id).strip():
            raise ValueError("workspace_id must be a concrete value when supplied")
        client = self._get_client()
        if client is None:
            return False
        try:
            query = client.table(self.TABLE).delete().eq("id", record_id)
            if workspace_id is not None:
                query = query.eq("workspace_id", workspace_id)
            query.execute()
            return True
        except Exception as e:
            logger.error("Failed to delete analytics event %s: %s", record_id, e)
            return False

    def record_post_published(
        self, topic: str, platform: str, post_id: str, *, workspace_id: str,
    ) -> None:
        workspace_id = str(workspace_id or "").strip()
        if not workspace_id or workspace_id.lower() in {"default", "unbound", "platform"}:
            raise ValueError("concrete workspace_id is required for published-post analytics")
        self.save({
            "event": "post_published",
            "topic": topic,
            "platform": platform,
            "post_id": post_id,
            "workspace_id": workspace_id,
        })

    def record_message(
        self, sender_id: str, direction: str, *, workspace_id: str,
    ) -> None:
        workspace_id = str(workspace_id or "").strip()
        if not workspace_id or workspace_id.lower() in {"default", "unbound", "platform"}:
            raise ValueError("concrete workspace_id is required for message analytics")
        self.save({
            "event": "message",
            "sender_id": sender_id,
            "direction": direction,
            "workspace_id": workspace_id,
        })

    def get_recent(
        self, limit: int = 50, *, workspace_id: str | None = None,
    ) -> list[dict]:
        """Read recent analytics; optionally enforce an exact workspace filter."""
        if workspace_id is not None and not str(workspace_id).strip():
            raise ValueError("workspace_id must be a concrete value when supplied")

        def buffered_rows() -> list[dict]:
            rows = self._buffer
            if workspace_id is not None:
                rows = [row for row in rows if row.get("workspace_id") == workspace_id]
            return list(reversed(rows[-limit:]))

        client = self._get_client()
        if client is None:
            return buffered_rows()
        try:
            query = client.table(self.TABLE).select("*")
            if workspace_id is not None:
                query = query.eq("workspace_id", workspace_id)
            result = query.order("recorded_at", desc=True).limit(limit).execute()
            rows = result.data if result and result.data else buffered_rows()
            if workspace_id is not None:
                rows = [row for row in rows if row.get("workspace_id") == workspace_id]
            return rows
        except Exception as e:
            logger.error("Failed to get recent analytics events: %s", e)
            return buffered_rows()

    def get_counts(self, *, workspace_id: str | None = None) -> dict:
        rows = self._buffer
        if workspace_id is not None:
            if not str(workspace_id).strip():
                raise ValueError("workspace_id must be a concrete value when supplied")
            rows = [row for row in rows if row.get("workspace_id") == workspace_id]
        return {
            "buffered_events": len(rows),
            "posts_published": sum(1 for e in rows if e.get("event") == "post_published"),
            "messages_handled": sum(1 for e in rows if e.get("event") == "message"),
        }
