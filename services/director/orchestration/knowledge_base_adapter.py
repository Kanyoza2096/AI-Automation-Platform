"""Workspace- and brand-scoped Knowledge Base retrieval for Director missions.

This adapter is deliberately offline: it never calls internet research providers.
It selects a topic from the exact brand's KDO Knowledge Base and returns bounded
source excerpts for dependent drafting specialists.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Iterable

from domain.content.topic_selector import (
    TopicSelector,
    UNCONFIGURED_CATEGORY,
    _knowledge_themes_for_brand,
)
from repositories.knowledge_repository import KnowledgeRepository
from services.knowledge_base import KnowledgeBase

from .contracts import EngineContribution, MissionTaskContext

logger = logging.getLogger(__name__)


def _entry_matches_allowed_themes(entry: Any, allowed_themes: set[str] | None) -> bool:
    """Keep semantic retrieval inside the same editorial themes as topic selection."""
    if allowed_themes is None:
        return True
    metadata = getattr(entry, "metadata", None)
    if not isinstance(metadata, dict):
        return False
    theme = str(metadata.get("theme") or "").strip().casefold()
    return bool(theme and theme in allowed_themes)


def _is_new_nature_brand(brand: Any) -> bool:
    try:
        from services.new_nature_scripture_context import (
            is_new_nature_bible_teaching_brand,
        )
        return bool(is_new_nature_bible_teaching_brand(brand))
    except Exception:
        return False


_ALLOWED_KB_TRUST_CLASSES = frozenset({
    "government",
    "regulatory",
    "peer_reviewed",
    "academic",
    "official_documentation",
    "publisher_primary",
})


def _load_approved_promoted_entries(
    *,
    repository: Any,
    supabase_client: Any,
    workspace_id: str,
    brand_id: str,
) -> list[Any]:
    """Return only exact content versions that passed review and were promoted.

    A KB row, source URL, trust label, or model summary is not enough on its
    own. The current content hash must match an approved review case, the
    promotion metadata must bind that exact case/hash/source, and the append-
    only promotion ledger must contain a matching promotion with no revocation.
    """
    if repository is None or supabase_client is None:
        raise RuntimeError("approved_knowledge_repository_unavailable")

    entries = repository.find_by_brand(brand_id, workspace_id) or []
    if not entries:
        return []

    cases_response = (
        supabase_client.table("knowledge_evidence_review_cases")
        .select(
            "id,knowledge_entry_id,workspace_id,brand_id,source_id,source_url,"
            "trust_class,content_sha256,review_status,reviewed_by,reviewed_at"
        )
        .eq("workspace_id", workspace_id)
        .eq("brand_id", brand_id)
        .eq("review_status", "approved")
        .limit(1000)
        .execute()
    )
    cases = list(getattr(cases_response, "data", None) or [])
    if len(cases) >= 1000:
        raise RuntimeError("approved_knowledge_review_case_scan_limit_reached")
    if not cases:
        return []

    eligible_cases: dict[str, dict[str, Any]] = {}
    entry_by_id = {str(getattr(item, "id", "") or ""): item for item in entries}
    for case in cases:
        entry_id = str(case.get("knowledge_entry_id") or "").strip()
        entry = entry_by_id.get(entry_id)
        if entry is None:
            continue
        metadata = getattr(entry, "metadata", None)
        metadata = metadata if isinstance(metadata, dict) else {}
        content = str(getattr(entry, "content", "") or "")
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        source_id = str(case.get("source_id") or "").strip()
        source_url = str(case.get("source_url") or "").strip()
        trust_class = str(case.get("trust_class") or "").strip().lower()
        case_id = str(case.get("id") or "").strip()
        if (
            not case_id
            or case.get("review_status") != "approved"
            or not str(case.get("reviewed_by") or "").strip()
            or not case.get("reviewed_at")
            or str(case.get("workspace_id") or "") != workspace_id
            or str(case.get("brand_id") or "") != brand_id
            or digest != str(case.get("content_sha256") or "")
            or trust_class not in _ALLOWED_KB_TRUST_CLASSES
            or not source_id
            or source_id.startswith("unverified-entry:")
            or not source_url.startswith("https://")
            or metadata.get("verified") is not True
            or str(metadata.get("evidence_review_case_id") or "") != case_id
            or str(metadata.get("evidence_content_sha256") or "") != digest
            or str(metadata.get("source_id") or "") != source_id
            or str(metadata.get("source_url") or "") != source_url
        ):
            continue
        eligible_cases[case_id] = case

    if not eligible_cases:
        return []

    events_response = (
        supabase_client.table("knowledge_evidence_promotion_events")
        .select(
            "case_id,knowledge_entry_id,workspace_id,brand_id,event_type,"
            "content_sha256,source_id,source_url"
        )
        .in_("case_id", list(eligible_cases))
        .limit(2000)
        .execute()
    )
    events = list(getattr(events_response, "data", None) or [])
    if len(events) >= 2000:
        raise RuntimeError("knowledge_evidence_promotion_event_scan_limit_reached")

    promoted: set[str] = set()
    revoked: set[str] = set()
    for event in events:
        case_id = str(event.get("case_id") or "")
        case = eligible_cases.get(case_id)
        if case is None:
            continue
        entry_id = str(case.get("knowledge_entry_id") or "")
        exact_binding = (
            str(event.get("knowledge_entry_id") or "") == entry_id
            and str(event.get("workspace_id") or "") == workspace_id
            and str(event.get("brand_id") or "") == brand_id
            and str(event.get("content_sha256") or "") == str(case.get("content_sha256") or "")
            and str(event.get("source_id") or "") == str(case.get("source_id") or "")
            and str(event.get("source_url") or "") == str(case.get("source_url") or "")
        )
        if not exact_binding:
            continue
        if event.get("event_type") == "promoted":
            promoted.add(case_id)
        elif event.get("event_type") == "revoked":
            revoked.add(case_id)

    approved_entry_ids = {
        str(case.get("knowledge_entry_id") or "")
        for case_id, case in eligible_cases.items()
        if case_id in promoted and case_id not in revoked
    }
    return [
        entry for entry in entries
        if str(getattr(entry, "id", "") or "") in approved_entry_ids
    ]


class _ApprovedPromotedKnowledgeRepository:
    """Read-only repository view over one prevalidated tenant-scoped KB set."""

    def __init__(self, entries: Iterable[Any]) -> None:
        self._entries = tuple(entries)

    def find_by_brand(self, brand_id: str, workspace_id: str) -> list[Any]:
        return [
            entry for entry in self._entries
            if str(getattr(entry, "brand_id", "") or "") == brand_id
            and str(getattr(entry, "workspace_id", "") or "") == workspace_id
        ]


class BrandKnowledgeBaseMissionAdapter:
    engine_id = "knowledge_base"
    scope_type = "workspace"
    capabilities = frozenset({"knowledge.retrieve_brand_material"})
    max_concurrency = 2
    timeout_seconds = 45.0

    def __init__(self, repository_client: Any = None) -> None:
        self._repository_client = repository_client

    async def invoke(self, context: MissionTaskContext) -> EngineContribution:
        if context.scope_type != "workspace" or not str(context.workspace_id or "").strip():
            raise ValueError("brand_knowledge_requires_workspace_scope")
        if context.capability != "knowledge.retrieve_brand_material":
            raise ValueError("brand_knowledge_capability_mismatch")

        started = datetime.now(timezone.utc)
        brand_id = str(context.inputs.get("brand_id") or "").strip()
        if not brand_id:
            raise ValueError("brand_knowledge_brand_id_required")
        workspace_id = str(context.workspace_id).strip()
        if workspace_id.lower() in {"default", "unbound", "platform"}:
            raise ValueError("brand_knowledge_active_workspace_required")
        if self._repository_client is None:
            raise RuntimeError("brand_knowledge_repository_unavailable")

        # Resolve the brand inside the already-authorized workspace. The
        # model-generated objective cannot choose or widen this identity.
        response = await asyncio.to_thread(
            lambda: self._repository_client.table("brands")
            .select("id,workspace_id,name,slug,style_category")
            .eq("id", brand_id)
            .eq("workspace_id", workspace_id)
            .limit(1)
            .execute()
        )
        rows = list(getattr(response, "data", None) or [])
        if not rows:
            raise ValueError("brand_knowledge_brand_not_found_in_workspace")
        brand_row = rows[0]
        brand = SimpleNamespace(
            id=brand_id,
            workspace_id=workspace_id,
            name=str(brand_row.get("name") or "")[:200],
            slug=str(brand_row.get("slug") or ""),
            style_category=str(brand_row.get("style_category") or ""),
        )

        repository = KnowledgeRepository(supabase_client=self._repository_client)
        eligible_entries = None
        if not _is_new_nature_brand(brand):
            # Other Director brand-content missions may use only the exact
            # currently approved and promoted content version for this brand.
            try:
                eligible_entries = await asyncio.to_thread(
                    _load_approved_promoted_entries,
                    repository=repository,
                    supabase_client=self._repository_client,
                    workspace_id=workspace_id,
                    brand_id=brand_id,
                )
            except Exception as exc:
                logger.warning(
                    "director_kb_approval_lookup_unavailable error_class=%s",
                    type(exc).__name__,
                )
                return EngineContribution(
                    engine_id=self.engine_id,
                    capability=context.capability,
                    task_id=context.task_id,
                    mission_id=context.mission_id,
                    workspace_id=workspace_id,
                    status="unavailable",
                    summary="Approved Knowledge Base evidence could not be checked; drafting is held.",
                    limitations=[
                        "The evidence-review and promotion ledger is unavailable; no unverified KB material may be used."
                    ],
                    source_metadata={
                        "source": "kdo_brand_knowledge_base",
                        "brand_id": brand_id,
                        "knowledge_base_only": True,
                        "approved_promoted_evidence_required": True,
                        "internet_research_used": False,
                    },
                    correlation_id=context.correlation_id,
                    started_at=started,
                    finished_at=datetime.now(timezone.utc),
                    authority="none",
                    side_effect_class="read_only",
                )
            if not eligible_entries:
                return EngineContribution(
                    engine_id=self.engine_id,
                    capability=context.capability,
                    task_id=context.task_id,
                    mission_id=context.mission_id,
                    workspace_id=workspace_id,
                    status="unavailable",
                    summary="No approved and promoted Knowledge Base evidence is available for this brand; drafting is held.",
                    limitations=[
                        "Quarantined, pending, unverified, stale, or unpromoted KB records cannot supply publishing topics or factual support.",
                        "No external research fallback is permitted.",
                    ],
                    source_metadata={
                        "source": "kdo_brand_knowledge_base",
                        "brand_id": brand_id,
                        "knowledge_base_only": True,
                        "approved_promoted_evidence_required": True,
                        "eligible_entry_count": 0,
                        "internet_research_used": False,
                    },
                    correlation_id=context.correlation_id,
                    started_at=started,
                    finished_at=datetime.now(timezone.utc),
                    authority="none",
                    side_effect_class="read_only",
                )
            repository = _ApprovedPromotedKnowledgeRepository(eligible_entries)
        selector = await asyncio.to_thread(
            TopicSelector,
            brand=brand,
            knowledge_repo=repository,
            knowledge_base_only=True,
        )
        topic, category = selector.pick()
        allowed_themes = _knowledge_themes_for_brand(brand)
        if category == UNCONFIGURED_CATEGORY:
            return EngineContribution(
                engine_id=self.engine_id,
                capability=context.capability,
                task_id=context.task_id,
                mission_id=context.mission_id,
                workspace_id=workspace_id,
                status="unavailable",
                summary="No topic is available in this brand's Knowledge Base; drafting is held.",
                limitations=["The brand-scoped Knowledge Base contains no eligible topic source."],
                source_metadata={
                    "source": "kdo_brand_knowledge_base",
                    "brand_id": brand_id,
                    "knowledge_base_only": True,
                    "internet_research_used": False,
                },
                correlation_id=context.correlation_id,
                started_at=started,
                finished_at=datetime.now(timezone.utc),
                authority="none",
                side_effect_class="read_only",
            )

        knowledge_base = KnowledgeBase(
            brand_id=brand_id,
            workspace_id=workspace_id,
            repository=repository,
        )
        try:
            if _is_new_nature_brand(brand):
                # New Nature's 31k+ verse corpus has an exact-reference lookup;
                # use it instead of hydrating the entire corpus into TF-IDF.
                from services.new_nature_scripture_context import (
                    is_lightweight_web_scripture_passage,
                )
                from services.scripture_passage_evidence import (
                    normalize_scripture_reference,
                    scripture_reference_from_topic,
                    scripture_verse_references,
                )
                passage_reference = scripture_reference_from_topic(topic)
                verse_references = scripture_verse_references(passage_reference or "")
                if not passage_reference or not verse_references:
                    raise ValueError("new_nature_kb_topic_reference_invalid")
                entries = await knowledge_base.find_scripture_entries_by_references(
                    [passage_reference, *verse_references]
                )
                expected = {
                    normalize_scripture_reference(reference)
                    for reference in verse_references
                }
                eligible_entries = [
                    entry for entry in entries
                    if is_lightweight_web_scripture_passage(
                        entry,
                        workspace_id=workspace_id,
                        brand_id=brand_id,
                    )
                ]
                available = {
                    normalize_scripture_reference(
                        (getattr(entry, "metadata", None) or {}).get("scripture_reference")
                    )
                    for entry in eligible_entries
                }
                if not expected.issubset(available):
                    eligible_entries = []
                eligible = [(entry, 1.0) for entry in eligible_entries]
            else:
                await knowledge_base.initialize()
                matches = await knowledge_base.search(
                    topic,
                    top_k=4,
                    exclude_retrieval_excluded=True,
                )
                eligible = [
                    (entry, score)
                    for entry, score in matches
                    if str(getattr(entry, "brand_id", "") or "") == brand_id
                    and str(getattr(entry, "workspace_id", "") or "") == workspace_id
                    and str(getattr(entry, "content", "") or "").strip()
                    and _entry_matches_allowed_themes(entry, allowed_themes)
                ]
        except Exception:
            return EngineContribution(
                engine_id=self.engine_id,
                capability=context.capability,
                task_id=context.task_id,
                mission_id=context.mission_id,
                workspace_id=workspace_id,
                status="unavailable",
                summary="The brand Knowledge Base could not be read; drafting is held.",
                limitations=["Knowledge Base retrieval failed; no external research fallback is permitted."],
                source_metadata={
                    "source": "kdo_brand_knowledge_base",
                    "brand_id": brand_id,
                    "knowledge_base_only": True,
                    "internet_research_used": False,
                },
                correlation_id=context.correlation_id,
                started_at=started,
                finished_at=datetime.now(timezone.utc),
                authority="none",
                side_effect_class="read_only",
            )
        if not eligible and not _is_new_nature_brand(brand):
            # TopicSelector derives candidates from KB titles/themes. If a
            # legacy entry's title is not repeated in its body, resolve that
            # exact selected title back to its own scoped KB record rather than
            # falling back to generic content or an external source.
            scoped_entries = await asyncio.to_thread(
                repository.find_by_brand, brand_id, workspace_id
            )
            for entry in scoped_entries or []:
                metadata = getattr(entry, "metadata", None)
                metadata = metadata if isinstance(metadata, dict) else {}
                if (
                    str(getattr(entry, "brand_id", "") or "") != brand_id
                    or str(getattr(entry, "workspace_id", "") or "") != workspace_id
                    or metadata.get("retrieval_excluded") is True
                    or not _entry_matches_allowed_themes(entry, allowed_themes)
                ):
                    continue
                title = str(
                    metadata.get("title") or getattr(entry, "title", "") or ""
                ).strip()
                if (
                    title.casefold() == topic.casefold()
                    and str(getattr(entry, "content", "") or "").strip()
                ):
                    eligible = [(entry, 1.0)]
                    break
        if not eligible:
            return EngineContribution(
                engine_id=self.engine_id,
                capability=context.capability,
                task_id=context.task_id,
                mission_id=context.mission_id,
                workspace_id=workspace_id,
                status="unavailable",
                summary="A candidate topic exists, but no matching Knowledge Base material was retrieved; drafting is held.",
                limitations=["No relevant brand-scoped source excerpts were found."],
                source_metadata={
                    "source": "kdo_brand_knowledge_base",
                    "brand_id": brand_id,
                    "knowledge_base_only": True,
                    "internet_research_used": False,
                },
                correlation_id=context.correlation_id,
                started_at=started,
                finished_at=datetime.now(timezone.utc),
                authority="none",
                side_effect_class="read_only",
            )

        excerpts = []
        evidence = []
        for entry, score in eligible:
            metadata = getattr(entry, "metadata", None)
            metadata = metadata if isinstance(metadata, dict) else {}
            title = str(metadata.get("title") or getattr(entry, "title", "") or topic).strip()[:180]
            excerpt = str(entry.content or "").strip()[:1300]
            if not excerpt:
                continue
            excerpts.append(f"[{title}] {excerpt}")
            evidence.append({
                "ref": f"kdo-kb:{entry.id}",
                "title": title,
                "source": "kdo_brand_knowledge_base",
                "score": round(float(score), 4),
            })
        if not excerpts:
            raise RuntimeError("brand_knowledge_retrieval_returned_empty_excerpts")

        summary = (
            f"KB_TOPIC: {topic}\n"
            f"KB_CATEGORY: {category}\n"
            "KB_SOURCE_MATERIAL:\n"
            + "\n\n".join(excerpts)
        )[:4000]
        return EngineContribution(
            engine_id=self.engine_id,
            capability=context.capability,
            task_id=context.task_id,
            mission_id=context.mission_id,
            workspace_id=workspace_id,
            status="completed",
            summary=summary,
            findings=[f"Selected topic from the brand Knowledge Base: {topic}"],
            evidence=evidence[:4],
            limitations=[
                "Source material is internal brand Knowledge Base content; it is not independently verified."
            ],
            confidence=max(0.0, min(1.0, float(eligible[0][1]))),
            source_metadata={
                "source": "kdo_brand_knowledge_base",
                "brand_id": brand_id,
                "category": category,
                "entries_retrieved": len(evidence),
                "knowledge_base_only": True,
                "approved_promoted_evidence_required": not _is_new_nature_brand(brand),
                "eligible_entry_count": (
                    len(eligible_entries)
                    if not _is_new_nature_brand(brand)
                    else len(eligible)
                ),
                "internet_research_used": False,
            },
            correlation_id=context.correlation_id,
            started_at=started,
            finished_at=datetime.now(timezone.utc),
            authority="none",
            side_effect_class="read_only",
        )
