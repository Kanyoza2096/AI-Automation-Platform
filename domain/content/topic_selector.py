from __future__ import annotations

import random
import logging
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional, TYPE_CHECKING

import yaml

if TYPE_CHECKING:
    from models.brand import Brand

logger = logging.getLogger(__name__)


_TOPIC_PRESETS_PATH = (
    Path(__file__).resolve().parents[2] / "config" / "brand_topic_presets.yaml"
)


@lru_cache(maxsize=1)
def _load_topic_presets() -> dict[str, Any]:
    """Load optional editorial topic presets; failure leaves existing sources intact."""
    try:
        with _TOPIC_PRESETS_PATH.open("r", encoding="utf-8") as handle:
            payload = yaml.safe_load(handle) or {}
        brands = payload.get("brands") if isinstance(payload, dict) else {}
        return brands if isinstance(brands, dict) else {}
    except FileNotFoundError:
        logger.debug("Brand topic preset file is absent: %s", _TOPIC_PRESETS_PATH)
    except Exception as exc:
        logger.warning("Brand topic presets unavailable: %s", exc)
    return {}


def _merge_topic_categories(
    primary: Optional[dict[str, list[str]]],
    additional: Optional[dict[str, list[str]]],
) -> dict[str, list[str]]:
    """Merge topic sources without mutating the brand's configured categories."""
    merged: dict[str, list[str]] = {}
    for source in (primary, additional):
        if not isinstance(source, dict):
            continue
        for raw_category, raw_topics in source.items():
            category = str(raw_category or "").strip()
            if not category or not isinstance(raw_topics, (list, tuple)):
                continue
            bucket = merged.setdefault(category, [])
            seen = {topic.casefold() for topic in bucket}
            for raw_topic in raw_topics:
                topic = str(raw_topic or "").strip()
                if topic and topic.casefold() not in seen:
                    bucket.append(topic)
                    seen.add(topic.casefold())
    return {category: topics for category, topics in merged.items() if topics}


def _topics_for_brand_preset(brand) -> Optional[dict[str, list[str]]]:
    """Return a preset only for its exact brand slug and required style category."""
    if brand is None:
        return None
    slug = str(getattr(brand, "slug", "") or "").strip().lower()
    style_category = str(
        getattr(brand, "style_category", "") or ""
    ).strip().lower()
    if not slug or not style_category:
        return None

    entry = _load_topic_presets().get(slug)
    if not isinstance(entry, dict):
        return None
    required_style = str(entry.get("style_category") or "").strip().lower()
    if required_style != style_category:
        return None

    categories = entry.get("categories")
    if not isinstance(categories, dict):
        return None
    normalized = _merge_topic_categories(categories, None)
    return normalized or None


def _knowledge_themes_for_brand(brand) -> Optional[set[str]]:
    """Return an exact-brand allowlist for KB themes used by Director missions.

    This constrains topic selection without introducing non-KB topic sources.
    A missing or mismatched preset deliberately preserves existing behaviour.
    """
    if brand is None:
        return None
    slug = str(getattr(brand, "slug", "") or "").strip().lower()
    style_category = str(
        getattr(brand, "style_category", "") or ""
    ).strip().lower()
    if not slug or not style_category:
        return None
    entry = _load_topic_presets().get(slug)
    if not isinstance(entry, dict):
        return None
    required_style = str(entry.get("style_category") or "").strip().lower()
    if required_style != style_category:
        return None
    raw_themes = entry.get("knowledge_themes")
    if not isinstance(raw_themes, (list, tuple)):
        return None
    themes = {
        str(theme).strip().casefold()
        for theme in raw_themes
        if str(theme).strip()
    }
    return themes or None


# ═══════════════════════════════════════════════════════════════════════════
# Sentinel category for the unconfigured fallback
# ═══════════════════════════════════════════════════════════════════════════
#
# When a brand has no custom_topics, no brand_config, no KB entries, and no
# platform fallback, TopicSelector returns a topic from the last-resort list.
# Callers that want to skip unconfigured brands can check
# `category == UNCONFIGURED_CATEGORY` and refuse to publish.
#
UNCONFIGURED_CATEGORY = "unconfigured"

_UNCONFIGURED_TOPICS: list[str] = [
    "This brand has no topic source configured; add custom_topics, "
    "brand_config.fallback_topics, or Knowledge Base entries.",
]

# Editorial themes observed in New Nature's historical Scripture-reflection
# metadata. Archived Spurgeon text is NOT reactivated or retrieved; each
# selected theme must be grounded afresh in the active WEB Scripture corpus.
_NEW_NATURE_DEVOTIONAL_THEMES: tuple[str, ...] = (
    "Christ", "love", "faith", "repentance", "prayer", "grace", "comfort",
    "worship", "heaven", "salvation", "holiness", "identity", "hope",
    "spiritual growth", "fellowship", "obedience", "Scripture",
    "perseverance", "wisdom", "humility", "providence",
)


# ═══════════════════════════════════════════════════════════════════════════
# V3.0 — DIRECTION FEATURE REMOVED
# ═══════════════════════════════════════════════════════════════════════════
#
# The direction-based topic generation feature (brand.topic_direction read
# by the model to invent topics) was removed in v3.0.
#
# Why: direction generation produced abstract topics from the brand charter
# that the corpus could not support. Retrieval returned irrelevant chunks
# because no record matched the topic. The prompt's quality contract
# demanded concrete evidence, so the model invented metrics to fill the
# gap. Result: fabricated engineering posts (e.g., "our auth latency was
# 250ms until we switched to JWT").
#
# The fix: topics come exclusively from the brand's Knowledge Base (or
# custom_topics, or brand_config.fallback_topics). Every topic is backed
# by at least one record, so retrieval is grounded and the model has
# nothing to invent.
#
# brands.topic_direction column is retained in the schema for backward
# compatibility with existing brand rows, but its value is no longer read
# by TopicSelector. Retire the column in a future migration once all brand
# rows have been reviewed and the frontend no longer writes to it.
# ═══════════════════════════════════════════════════════════════════════════


def _is_new_nature_bible_teaching_brand(brand) -> bool:
    try:
        from services.new_nature_scripture_context import (
            is_new_nature_bible_teaching_brand,
        )
        return is_new_nature_bible_teaching_brand(brand)
    except Exception:
        return False



def _find_topic_candidates(
    knowledge_repo, brand_id: str, workspace_id: str, *,
    allowed_themes: Optional[set[str]] = None, doc_type: Optional[str] = None,
):
    """Prefer metadata-only reads while retaining compatibility with older repositories."""
    lookup = getattr(knowledge_repo, "find_topic_candidates_by_brand", None)
    if callable(lookup):
        candidates = lookup(
            brand_id, workspace_id,
            allowed_themes=allowed_themes, doc_type=doc_type,
        )
        if candidates or doc_type:
            return candidates
        # Preserve legacy content-derived topics only when the lightweight
        # metadata query found no usable topic rows at all. The common path
        # never transfers full source bodies during topic selection.
    return knowledge_repo.find_by_brand(brand_id, workspace_id)


def _build_new_nature_bible_study_categories(
    brand, knowledge_repo=None
) -> Optional[dict[str, list[str]]]:
    """Build study topics only from this brand's active Bible-corpus records.

    The New Nature legacy devotional topic pool and generic brand fallbacks are
    intentionally excluded. Each candidate is a bounded, contiguous passage
    assembled from the workspace/brand-scoped 66-book corpus. This selects a
    passage, not an editorial conclusion; the teaching prompt and Scripture
    retrieval/validation pipeline remain responsible for interpretation.
    """
    if not brand or not getattr(brand, "id", None) or knowledge_repo is None:
        return None
    workspace_id = getattr(brand, "workspace_id", None)
    if (
        not isinstance(workspace_id, str)
        or not workspace_id.strip()
        or workspace_id.strip().lower() in {"default", "unbound", "platform"}
    ):
        logger.warning(
            "New Nature TopicSelector: refusing unscoped Bible-corpus lookup"
        )
        return None

    try:
        entries = _find_topic_candidates(
            knowledge_repo, brand.id, workspace_id,
            doc_type="bible_passage_text",
        ) or []
    except Exception as exc:
        logger.warning("New Nature Bible topic lookup failed: %s", exc)
        return None

    chapters: dict[tuple[str, str, int], set[int]] = {}
    book_orders: dict[str, int] = {}
    for entry in entries:
        if str(getattr(entry, "doc_type", "") or "").casefold() != "bible_passage_text":
            continue
        metadata = getattr(entry, "metadata", None)
        if not isinstance(metadata, dict):
            continue
        if metadata.get("retrieval_excluded") is True:
            continue
        if metadata.get("source_type") != "bible_passage_text":
            continue
        book = str(metadata.get("book_name") or "").strip()
        testament = str(metadata.get("testament") or "").strip()
        try:
            chapter = int(metadata.get("chapter"))
            verse = int(metadata.get("verse"))
        except (TypeError, ValueError):
            continue
        if not book or testament not in {"Old Testament", "New Testament"}:
            continue
        if chapter < 1 or verse < 1:
            continue
        key = (testament, book, chapter)
        chapters.setdefault(key, set()).add(verse)
        try:
            book_orders[book] = int(metadata.get("book_order") or 999)
        except (TypeError, ValueError):
            book_orders[book] = 999

    categories: dict[str, list[str]] = {
        "Old Testament Bible Studies": [],
        "New Testament Bible Studies": [],
    }
    for (testament, book, chapter), verse_set in sorted(
        chapters.items(),
        key=lambda item: (
            0 if item[0][0] == "Old Testament" else 1,
            book_orders.get(item[0][1], 999),
            item[0][2],
        ),
    ):
        verses = sorted(verse_set)
        # Form bounded ranges of up to eight consecutive verses. Do not
        # bridge gaps or invent verse numbers when the corpus is incomplete.
        run: list[int] = []
        ranges: list[tuple[int, int]] = []
        for verse in verses:
            if run and (verse != run[-1] + 1 or len(run) >= 8):
                if len(run) >= 3:
                    ranges.append((run[0], run[-1]))
                run = []
            run.append(verse)
        if len(run) >= 3:
            ranges.append((run[0], run[-1]))
        for start_verse, end_verse in ranges:
            reference = (
                f"{book} {chapter}:{start_verse}"
                if start_verse == end_verse
                else f"{book} {chapter}:{start_verse}-{end_verse}"
            )
            categories[testament + " Bible Studies"].append(
                f"{reference} — Bible passage study"
            )

    categories = {name: topics for name, topics in categories.items() if topics}
    if categories:
        # Restore the devotional strand without reactivating archived source
        # text. Require the active passage corpus first; normal Scripture
        # retrieval and citation validation remain mandatory.
        categories["Devotional Reflections"] = [
            f"Devotional reflection on {theme} in Scripture"
            for theme in _NEW_NATURE_DEVOTIONAL_THEMES
        ]
    if not categories:
        logger.error(
            "New Nature TopicSelector: no eligible Bible-corpus passage topics; "
            "refusing legacy devotional or generic topic fallback"
        )
        return None
    logger.info(
        "New Nature TopicSelector: loaded %d Bible-study passage topics from "
        "workspace-scoped corpus",
        sum(len(topics) for topics in categories.values()),
    )
    return categories


def _build_categories_from_knowledge_base(
    brand, knowledge_repo=None, allowed_themes: Optional[set[str]] = None
) -> Optional[dict[str, list[str]]]:
    """Query the brand's Knowledge Base and build topics from it.

    Reads `metadata.title` and `metadata.theme` from each entry — the
    fields the bulk ingestion writes. Falls back to `entry.title` and
    content-derived topics for legacy records. Categories are grouped
    by theme; topics within each category are the entry titles.
    """
    if not brand or not getattr(brand, 'id', None):
        return None
    if knowledge_repo is None:
        return None

    try:
        workspace_id = getattr(brand, "workspace_id", None)
        if (
            not isinstance(workspace_id, str)
            or not workspace_id.strip()
            or workspace_id.strip().lower() in {"default", "unbound", "platform"}
        ):
            logger.warning(
                "TopicSelector: refusing unscoped KB topic lookup for brand '%s'",
                getattr(brand, "name", "unknown"),
            )
            return None
        entries = _find_topic_candidates(
            knowledge_repo, brand.id, workspace_id,
            allowed_themes=allowed_themes,
        )
        if not entries:
            logger.info(
                "TopicSelector: No KB entries for brand '%s' (id=%s)",
                getattr(brand, 'name', 'unknown'), brand.id,
            )
            return None

        kb_categories: dict[str, list[str]] = {}
        for entry in entries:
            if (
                str(getattr(entry, "brand_id", "") or "") != str(brand.id)
                or str(getattr(entry, "workspace_id", "") or "") != str(workspace_id)
            ):
                continue
            metadata = getattr(entry, "metadata", None) or {}
            if not isinstance(metadata, dict) or metadata.get("retrieval_excluded") is True:
                continue
            theme = str(metadata.get('theme') or '').strip()
            if allowed_themes is not None and theme.casefold() not in allowed_themes:
                continue
            meta_title = str(metadata.get('title') or '').strip()

            if meta_title:
                topic = meta_title
            elif getattr(entry, 'title', None) and entry.title.strip():
                topic = entry.title.strip()
            elif getattr(entry, 'content', None) and entry.content.strip():
                first_sentence = entry.content.strip().split('.')[0].strip()
                topic = first_sentence[:100] if len(first_sentence) > 100 else first_sentence
            else:
                continue

            if theme:
                cat_display = theme.replace('_', ' ').title()
            else:
                cat = getattr(entry, 'doc_type', None) or 'general'
                cat_display = cat.replace('_', ' ').title()

            if cat_display not in kb_categories:
                kb_categories[cat_display] = []
            if topic not in kb_categories[cat_display]:
                kb_categories[cat_display].append(topic)

        # Comparison topics can combine unrelated subjects. Director's exact
        # brand-theme mode must select one KB title per post instead.
        if allowed_themes is None:
            for cat_name, topics in list(kb_categories.items()):
                if len(topics) >= 2:
                    for i in range(len(topics) - 1):
                        for j in range(i + 1, min(i + 4, len(topics))):
                            vs_topic = f"{topics[i]} vs {topics[j]}"
                            if vs_topic not in kb_categories[cat_name]:
                                kb_categories[cat_name].append(vs_topic)

        if kb_categories:
            total = sum(len(v) for v in kb_categories.values())
            logger.info(
                "TopicSelector: Loaded %d topics across %d categories from KB for brand '%s'",
                total, len(kb_categories), getattr(brand, 'name', 'unknown'),
            )
            return kb_categories
    except Exception as e:
        logger.warning(
            "TopicSelector: KB query failed for brand '%s': %s",
            getattr(brand, 'name', 'unknown'), e,
        )
    return None


def _categories_from_brand_config(brand) -> Optional[dict[str, list[str]]]:
    """Load fallback_topics and keywords from brand_config table."""
    if not brand:
        return None
    brand_id = getattr(brand, "id", None) or getattr(brand, "brand_id", None)
    if not brand_id:
        return None
    workspace_id = (
        getattr(brand, "workspace_id", None)
        or getattr(brand, "tenant_id", None)
        or "default"
    )
    try:
        from core.brand_content_config import get_brand_content_config
        cfg = get_brand_content_config(str(brand_id), str(workspace_id))
    except Exception as exc:
        logger.debug("brand_config load failed: %s", exc)
        return None

    categories: dict[str, list[str]] = {}
    topics = list(cfg.fallback_topics or [])
    if topics:
        if cfg.content_categories:
            categories = {str(c): [] for c in cfg.content_categories}
            cats = list(categories.keys()) or ["Brand Topics"]
            for i, t in enumerate(topics):
                categories[cats[i % len(cats)]].append(str(t))
        else:
            categories["Brand Topics"] = [str(t) for t in topics]

    keywords = list(cfg.keywords or [])
    if keywords:
        kw_topics = [f"Thoughts on {kw}" for kw in keywords if kw]
        if "Keywords" not in categories:
            categories["Keywords"] = []
        categories["Keywords"].extend(kw_topics)

    categories = {k: v for k, v in categories.items() if v}
    return categories or None


class TopicSelector:
    """Selects topics for content generation from configured sources.

    Priority order:
      1. Brand's custom_topics (if configured in brand settings)
      2. brand_config.fallback_topics + keywords (Supabase)
      3. Brand's Knowledge Base entries (dynamically queried)
      4. Platform fallback topics
      5. Unconfigured sentinel (single honest message; callers may skip)

    V3.0 — DIRECTION REMOVED
      The direction-based generation path was removed in v3.0. See the
      module docstring above for the rationale. Topics now come
      exclusively from the KB, custom_topics, or brand_config — never
      from a brand charter interpreted by the model.
    """

    def __init__(
        self,
        brand=None,
        categories: Optional[dict[str, list[str]]] = None,
        knowledge_repo=None,
        knowledge_base_only: bool = False,
    ) -> None:
        import threading

        self.brand = brand
        self._lock = threading.Lock()
        self._categories: dict[str, list[str]] = {}
        self._unused: list[str] = []

        if categories is not None:
            self._categories = categories
            return

        if _is_new_nature_bible_teaching_brand(brand):
            # The Bible corpus is the sole topic authority for New Nature.
            # Do not merge legacy custom_topics, devotional presets, or
            # generic brand/platform fallbacks into its posting direction.
            self._categories = (
                _build_new_nature_bible_study_categories(brand, knowledge_repo)
                or {UNCONFIGURED_CATEGORY: list(_UNCONFIGURED_TOPICS)}
            )
            return

        if knowledge_base_only:
            # Director scheduled missions explicitly require KB provenance.
            # Never substitute custom topics, editorial presets, brand_config,
            # platform defaults, or model-generated topics when the KB is empty.
            allowed_themes = _knowledge_themes_for_brand(brand)
            self._categories = (
                _build_categories_from_knowledge_base(
                    brand, knowledge_repo, allowed_themes=allowed_themes
                )
                or {UNCONFIGURED_CATEGORY: list(_UNCONFIGURED_TOPICS)}
            )
            return

        preset_categories = _topics_for_brand_preset(brand)

        if brand and getattr(brand, 'custom_topics', None):
            if isinstance(brand.custom_topics, dict) and brand.custom_topics:
                self._categories = _merge_topic_categories(
                    brand.custom_topics, preset_categories
                )
                logger.info(
                    "TopicSelector: Using custom_topics plus %d editorial preset categories "
                    "for brand '%s' (%d categories)",
                    len(preset_categories or {}),
                    brand.name,
                    len(self._categories),
                )
                return

        bc = _categories_from_brand_config(brand)
        if bc:
            self._categories = _merge_topic_categories(bc, preset_categories)
            logger.info(
                "TopicSelector: Using brand_config topics plus editorial preset for brand '%s' "
                "(%d categories)",
                getattr(brand, "name", "unknown") if brand else "default",
                len(self._categories),
            )
            return

        kb_categories = _build_categories_from_knowledge_base(brand, knowledge_repo)
        if kb_categories:
            self._categories = _merge_topic_categories(
                kb_categories, preset_categories
            )
            return

        if preset_categories:
            self._categories = preset_categories
            logger.info(
                "TopicSelector: Using editorial topic preset for brand '%s' (%d categories)",
                getattr(brand, "name", "unknown") if brand else "default",
                len(self._categories),
            )
            return

        try:
            from core.brand_content_config import get_fallback_topics
            brand_id = str(getattr(brand, "id", None) or getattr(brand, "name", None) or "default")
            ws = str(getattr(brand, "workspace_id", None) or "default")
            topics = get_fallback_topics(brand_id, ws)
            if topics:
                self._categories = {"General": list(topics)}
                logger.info(
                    "TopicSelector: Using platform fallback topics for brand '%s' (%d topics)",
                    getattr(brand, "name", brand_id),
                    len(topics),
                )
                return
        except Exception as fb_exc:
            logger.debug("TopicSelector platform fallback failed: %s", fb_exc)

        logger.error(
            "TopicSelector: Brand '%s' (id=%s) has no configured topic source. "
            "Add one of: custom_topics, brand_config.fallback_topics, or "
            "Knowledge Base entries. Returning unconfigured sentinel.",
            getattr(brand, 'name', 'unknown') if brand else 'default',
            getattr(brand, 'id', None) if brand else None,
        )
        self._categories = {UNCONFIGURED_CATEGORY: list(_UNCONFIGURED_TOPICS)}

    # ------------------------------------------------------------------
    # Selection
    # ------------------------------------------------------------------

    def pick(self, category: Optional[str] = None) -> tuple[str, str]:
        with self._lock:
            if not self._categories:
                logger.error(
                    "TopicSelector: pick() called on an empty selector. "
                    "This indicates the constructor was bypassed."
                )
                return (_UNCONFIGURED_TOPICS[0], UNCONFIGURED_CATEGORY)

            if category and category in self._categories:
                cat = category
            else:
                cat = self._next_category_locked()

            topics = self._categories.get(cat, [])
            if not topics:
                return (_UNCONFIGURED_TOPICS[0], UNCONFIGURED_CATEGORY)

            topic = random.choice(topics)
            return topic, cat

    def _next_category_locked(self) -> str:
        if not self._unused:
            self._unused = list(self._categories.keys())
            random.shuffle(self._unused)
        return self._unused.pop()

    def has_topics(self) -> bool:
        return len(self._categories) > 0

    def is_configured(self) -> bool:
        return (
            bool(self._categories)
            and UNCONFIGURED_CATEGORY not in self._categories
        )

    def all_categories(self) -> list[str]:
        return list(self._categories.keys())

    def topics_for(self, category: str) -> list[str]:
        return list(self._categories.get(category, []))

    def total_topics(self) -> int:
        return sum(len(v) for v in self._categories.values())


topic_selector = TopicSelector()


__all__ = [
    "TopicSelector",
    "topic_selector",
    "UNCONFIGURED_CATEGORY",
]
