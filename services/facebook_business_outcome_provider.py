"""Workspace-bound Facebook Page Insights provider for business outcome verification.

This adapter is deliberately narrow: it measures one Facebook post explicitly
bound to a governed decision. It never chooses a page, brand, or post globally.
"""
from __future__ import annotations

import asyncio
import hashlib
import math
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

import requests

from services.v69_tenant_social_account_resolver import (
    TenantSocialAccountResolver,
    TenantAccountResolutionError,
)


class FacebookMeasurementError(RuntimeError):
    """Facebook could not supply trustworthy measurement evidence."""


# Contract metric -> Graph API metric. Keep this allowlist explicit.
_METRICS = {
    "facebook_post_media_views": "post_media_view",
    "facebook_post_unique_media_viewers": "post_total_media_view_unique",
    "facebook_post_clicks": "post_clicks",
    "facebook_post_reactions_like_total": "post_reactions_like_total",
}


class FacebookPostInsightsProvider:
    """Fetch a metric for the exact Facebook post attached to a governed decision.

    Required decision metadata (set by trusted mission/decision composition):
      - objective_id
      - brand_id
      - platform == "facebook"
      - platform_post_id

    The provider rechecks the post row against workspace, brand and platform,
    then resolves exactly one tenant-owned Facebook account through KDO's
    strict tenant social-account resolver. Credentials never enter evidence.
    """

    provider_name = "facebook_graph_post_insights"
    graph_version = "v27.0"

    def __init__(self, *, supabase_client: Any, timeout_seconds: float = 15.0):
        if supabase_client is None:
            raise ValueError("explicit_supabase_client_required")
        self._db = supabase_client
        self._timeout = max(1.0, min(float(timeout_seconds), 30.0))
        self._resolver = TenantSocialAccountResolver(supabase_client)

    async def fetch_measurement(
        self,
        *,
        workspace_id: str,
        decision_id: str,
        objective_id: str,
        metric: str,
        since: datetime,
    ) -> dict[str, Any]:
        workspace_id = str(workspace_id or "").strip()
        decision_id = str(decision_id or "").strip()
        objective_id = str(objective_id or "").strip()
        graph_metric = _METRICS.get(str(metric or "").strip())
        if not workspace_id or not decision_id or not objective_id:
            raise FacebookMeasurementError("measurement_identity_required")
        if graph_metric is None:
            raise FacebookMeasurementError("facebook_metric_not_supported")

        from core.decision_gate import decision_gate

        decision = decision_gate.get(decision_id, fresh=True)
        if decision is None or str(getattr(decision, "workspace_id", "")) != workspace_id:
            raise FacebookMeasurementError("governed_decision_workspace_mismatch")
        metadata = getattr(decision, "metadata", {}) or {}
        if str(metadata.get("objective_id") or "") != objective_id:
            raise FacebookMeasurementError("decision_objective_binding_mismatch")
        if str(metadata.get("platform") or "").lower() != "facebook":
            raise FacebookMeasurementError("decision_platform_binding_required")

        brand_id = str(metadata.get("brand_id") or "").strip()
        # Publishing records the provider object ID on the governed decision
        # as part of its verified execution receipt. Read that canonical field
        # first; metadata fallback supports trusted decision issuers that bind
        # the post before verification.
        post_id = str(
            getattr(decision, "platform_post_id", None)
            or metadata.get("platform_post_id")
            or ""
        ).strip()
        if not brand_id or not post_id:
            raise FacebookMeasurementError("decision_post_and_brand_binding_required")

        # Reconfirm that the exact provider post belongs to this workspace/brand.
        try:
            response = (
                self._db.table("posts")
                .select("id,workspace_id,brand_id,platform,platform_post_id")
                .eq("workspace_id", workspace_id)
                .eq("brand_id", brand_id)
                .eq("platform", "facebook")
                .eq("platform_post_id", post_id)
                .limit(2)
                .execute()
            )
        except Exception as exc:
            raise FacebookMeasurementError("published_post_lookup_failed") from exc
        rows = response.data or []
        if len(rows) != 1:
            raise FacebookMeasurementError(
                "published_post_not_found" if not rows else "ambiguous_published_post"
            )
        post = rows[0]
        if (
            str(post.get("workspace_id") or "") != workspace_id
            or str(post.get("brand_id") or "") != brand_id
            or str(post.get("platform") or "").lower() != "facebook"
            or str(post.get("platform_post_id") or "") != post_id
        ):
            raise FacebookMeasurementError("published_post_tenant_binding_mismatch")

        try:
            binding = self._resolver.resolve(
                workspace_id=workspace_id,
                brand_id=brand_id,
                platform="facebook",
            )
        except TenantAccountResolutionError as exc:
            raise FacebookMeasurementError("tenant_facebook_account_unavailable") from exc

        account = binding.account
        token = str(getattr(account, "access_token", "") or "").strip()
        if not token or not binding.platform_account_id:
            raise FacebookMeasurementError("facebook_account_credentials_unavailable")

        # Ensure the post ID is associated with the selected Page. Facebook
        # post IDs are page-scoped; reject mismatched page prefixes where
        # Graph's canonical page_post_id form is present.
        page_prefix = post_id.split("_", 1)[0] if "_" in post_id else ""
        if page_prefix and page_prefix != str(binding.platform_account_id):
            raise FacebookMeasurementError("facebook_post_page_binding_mismatch")

        url = (
            f"https://graph.facebook.com/{self.graph_version}/"
            f"{quote(post_id, safe='')}/insights"
        )
        params = {"metric": graph_metric, "access_token": token}

        def _get():
            response = requests.get(url, params=params, timeout=self._timeout)
            if response.status_code != 200:
                raise FacebookMeasurementError(
                    f"facebook_graph_api_http_{response.status_code}"
                )
            try:
                return response.json()
            except ValueError as exc:
                raise FacebookMeasurementError("facebook_graph_api_invalid_json") from exc

        try:
            payload = await asyncio.to_thread(_get)
        except FacebookMeasurementError:
            raise
        except Exception as exc:
            raise FacebookMeasurementError("facebook_graph_api_request_failed") from exc

        if not isinstance(payload, dict) or payload.get("error"):
            raise FacebookMeasurementError("facebook_graph_api_measurement_unavailable")
        data = payload.get("data")
        if not isinstance(data, list) or len(data) != 1:
            raise FacebookMeasurementError("facebook_graph_metric_missing_or_ambiguous")
        item = data[0]
        if not isinstance(item, dict) or item.get("name") != graph_metric:
            raise FacebookMeasurementError("facebook_graph_metric_identity_mismatch")
        values = item.get("values")
        if not isinstance(values, list) or len(values) != 1:
            raise FacebookMeasurementError("facebook_graph_metric_value_missing_or_ambiguous")
        value_entry = values[0] if isinstance(values[0], dict) else {}
        raw_value = value_entry.get("value")
        if isinstance(raw_value, bool):
            raise FacebookMeasurementError("facebook_graph_metric_value_invalid")
        try:
            value = float(raw_value)
        except (TypeError, ValueError) as exc:
            raise FacebookMeasurementError("facebook_graph_metric_value_invalid") from exc
        if not math.isfinite(value) or value < 0:
            raise FacebookMeasurementError("facebook_graph_metric_value_invalid")

        # Meta refreshes most Page Insights metrics roughly daily. Use the
        # source end_time, not request time, as the evidence measurement time.
        # Without an authoritative timestamp we cannot prove freshness.
        end_time = str(value_entry.get("end_time") or "").strip()
        if not end_time:
            raise FacebookMeasurementError("facebook_graph_metric_timestamp_missing")
        try:
            measured_at = datetime.fromisoformat(end_time.replace("Z", "+00:00"))
        except ValueError as exc:
            raise FacebookMeasurementError("facebook_graph_metric_timestamp_invalid") from exc
        if measured_at.tzinfo is None:
            raise FacebookMeasurementError("facebook_graph_metric_timestamp_invalid")
        measured_at = measured_at.astimezone(timezone.utc)

        if not isinstance(since, datetime) or since.tzinfo is None:
            raise FacebookMeasurementError("measurement_window_invalid")
        since_utc = since.astimezone(timezone.utc)
        now = datetime.now(timezone.utc)
        if measured_at > now + timedelta(minutes=5):
            raise FacebookMeasurementError("facebook_graph_metric_timestamp_in_future")
        if measured_at < since_utc:
            raise FacebookMeasurementError("facebook_graph_metric_stale")

        # Stable evidence identity for this exact decision/post/metric/value
        # observation; no credential or raw API response is persisted.
        fingerprint = "|".join(
            (workspace_id, decision_id, objective_id, post_id, metric,
             format(value, ".12g"), measured_at.isoformat())
        )
        measurement_id = hashlib.sha256(fingerprint.encode()).hexdigest()
        return {
            "workspace_id": workspace_id,
            "decision_id": decision_id,
            "objective_id": objective_id,
            "metric": metric,
            "value": value,
            "measurement_id": measurement_id,
            "provider": self.provider_name,
            "measurement_scope": "lifetime_snapshot",
            "measured_at": measured_at.isoformat(),
            "evidence_ref": f"facebook-insights:{post_id}:{graph_metric}:{measurement_id}",
        }


__all__ = ["FacebookMeasurementError", "FacebookPostInsightsProvider"]
