"""New Nature's narrow lightweight Scripture retrieval boundary.

This module consumes the imported WEB 66-book corpus under KDO's existing
lightweight integrity gate. It deliberately does not verify, approve, promote,
or authorize evidence. The original per-brand governance fields remain false
or pending exactly as stored.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any
from urllib.parse import urlparse

WEB_ARCHIVE_URL = "https://ebible.org/Scriptures/eng-web_html.zip"
WEB_ARCHIVE_SHA256 = "0d26cb5c41cc53b928ff333b85635170c760beb14030ad7955ffb1d534a62d71"
WEB_DATASET_FILE = "web_classic_66_verses.jsonl"
WEB_DATASET_SHA256 = "12d6c06e67b98d93cc84544f38fef589c980584ed8a5ffc7782ad965f224614c"
WEB_DATASET_SIZE_BYTES = 20752372
WEB_TRANSLATION = "World English Bible Classic"
WEB_TRANSLATION_ID = "WEB"
WEB_TRANSLATION_VERSION = "2020 stable text edition (as stated in source archive)"
WEB_SOURCE_NAME = "eBible.org — World English Bible Classic"
_MAX_CONTEXT_VERSES = 50


def is_new_nature_bible_teaching_brand(brand: Any) -> bool:
    """Match New Nature by stable identity, not its legacy devotional style key.

    The persisted brand style may remain "devotional"; the editorial
    override is applied at prompt construction without mutating that row.
    """
    slug = str(getattr(brand, "slug", "") or "").strip().casefold()
    name = str(getattr(brand, "name", "") or "").strip().casefold()
    return (
        slug == "new-nature-in-christ-community"
        and name == "new nature in christ community"
    )


def _int_value(value: Any) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _metadata(entry: Any) -> dict[str, Any]:
    value = getattr(entry, "metadata", None)
    return value if isinstance(value, dict) else {}


def is_lightweight_web_scripture_passage(
    entry: Any,
    *,
    workspace_id: str,
    brand_id: str,
) -> bool:
    """Check exact New Nature WEB provenance and integrity, not evidence trust."""
    if not workspace_id or not brand_id:
        return False
    if str(getattr(entry, "workspace_id", "") or "") != str(workspace_id):
        return False
    if str(getattr(entry, "brand_id", "") or "") != str(brand_id):
        return False
    if str(getattr(entry, "doc_type", "") or "").casefold() != "bible_passage_text":
        return False

    metadata = _metadata(entry)
    content = str(getattr(entry, "content", "") or "")
    if not content.strip() or metadata.get("retrieval_excluded") is True:
        return False

    # These are deliberate operator states. The lightweight path must never
    # silently rewrite them into evidence-review or promotion authority.
    if (
        metadata.get("source_type") != "bible_passage_text"
        or metadata.get("verified") is not False
        or metadata.get("approval_granted") is not False
        or metadata.get("publishing_evidence_authorized") is not False
        or metadata.get("intake_status") != "candidate_only"
        or metadata.get("rights_review_status") != "not_reviewed"
        or metadata.get("trusted_source_capture_status") != "not_captured"
        or metadata.get("evidence_review_status") != "not_submitted"
    ):
        return False

    if (
        metadata.get("translation_id") != WEB_TRANSLATION_ID
        or metadata.get("translation") != WEB_TRANSLATION
        or metadata.get("translation_version") != WEB_TRANSLATION_VERSION
        or metadata.get("source_name") != WEB_SOURCE_NAME
        or metadata.get("source_archive_url") != WEB_ARCHIVE_URL
        or metadata.get("source_archive_sha256") != WEB_ARCHIVE_SHA256
        or metadata.get("source_dataset_file") != WEB_DATASET_FILE
        or metadata.get("source_dataset_sha256") != WEB_DATASET_SHA256
        or _int_value(metadata.get("source_dataset_size_bytes")) != WEB_DATASET_SIZE_BYTES
        or str(metadata.get("source_archive_name") or "") != "eng-web_html.zip"
        or str(metadata.get("rights_status") or "").casefold() != "public_domain"
    ):
        return False

    rights_basis = str(metadata.get("rights_basis") or "").casefold()
    if not all(
        phrase in rights_basis
        for phrase in (
            "world english bible",
            "public domain",
            "copying",
            "publishing",
            "distributing",
            "quoting",
        )
    ):
        return False

    book_code = str(metadata.get("book_code") or "").strip().upper()
    chapter = _int_value(metadata.get("chapter"))
    verse = _int_value(metadata.get("verse"))
    book_name = str(metadata.get("book_name") or "").strip()
    scripture_reference = str(metadata.get("scripture_reference") or "").strip()
    source_archive_file = str(metadata.get("source_archive_file") or "").strip()
    source_id = str(metadata.get("source_id") or "").strip()
    source_url = str(metadata.get("source_url") or "").strip()
    if (
        not re.fullmatch(r"[A-Z0-9]{3}", book_code)
        or chapter is None
        or verse is None
        or not book_name
        or not source_id
        or any(char.isspace() for char in source_id)
    ):
        return False

    # eBible uses three-digit chapter filenames for Psalms (PSA001.htm),
    # while the other books use two digits (for example, JHN03.htm).
    # Keep the exact archive naming convention for both cases.
    chapter_width = 3 if book_code == "PSA" else 2
    expected_file = f"{book_code}{chapter:0{chapter_width}d}.htm"
    expected_source_id = (
        f"ebible:web-classic-2020:{expected_file}:{book_code}:{chapter}:{verse}"
    )
    expected_source_url = f"https://ebible.org/eng-web/{expected_file}"
    if (
        source_archive_file != expected_file
        or source_id != expected_source_id
        or source_url != expected_source_url
    ):
        return False

    parsed_url = urlparse(source_url)
    if (
        parsed_url.scheme != "https"
        or parsed_url.hostname != "ebible.org"
        or parsed_url.path != f"/eng-web/{expected_file}"
        or parsed_url.username
        or parsed_url.password
    ):
        return False

    try:
        from services.scripture_passage_evidence import (
            _scripture_reference_components,
            normalize_scripture_reference,
        )
        components = _scripture_reference_components(scripture_reference)
    except Exception:
        return False
    if components is None:
        return False
    _book_key, reference_chapter, start_verse, end_verse, _book = components
    if (
        reference_chapter != chapter
        or start_verse != verse
        or end_verse != verse
        or normalize_scripture_reference(scripture_reference)
        != normalize_scripture_reference(f"{_book} {chapter}:{verse}")
    ):
        return False

    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    if metadata.get("intake_content_sha256") != digest:
        return False

    # The lightweight checker is an integrity screen only. Its warning-only
    # treatment of absent trust_class is intentional for this imported corpus.
    try:
        from services.lightweight_knowledge_checks import check_knowledge_entry
        check = check_knowledge_entry(content, metadata)
    except Exception:
        return False
    return (
        check.get("status") == "checked"
        and not check.get("issues")
        and check.get("content_sha256") == digest
        and check.get("source_url_valid_https") is True
        and check.get("stable_source_id_present") is True
        and check.get("verified") is False
        and check.get("approval_granted") is False
        and check.get("publishing_evidence_authorized") is False
    )


def collect_lightweight_web_scripture_verse_range(
    entries: list[Any],
    *,
    requested_reference: str,
    workspace_id: str,
    brand_id: str,
) -> list[Any]:
    """Return a complete contiguous WEB passage or no verses at all."""
    from services.scripture_passage_evidence import (
        normalize_scripture_reference,
        scripture_verse_references,
    )

    expected_references = scripture_verse_references(requested_reference)
    if not expected_references or len(expected_references) > _MAX_CONTEXT_VERSES:
        return []
    expected_keys = [normalize_scripture_reference(ref) for ref in expected_references]

    groups: dict[tuple[str, ...], dict[str, list[Any]]] = {}
    for entry in entries or []:
        if not is_lightweight_web_scripture_passage(
            entry, workspace_id=workspace_id, brand_id=brand_id
        ):
            continue
        metadata = _metadata(entry)
        reference_key = normalize_scripture_reference(metadata.get("scripture_reference"))
        if reference_key not in set(expected_keys):
            continue
        source_url = urlparse(str(metadata.get("source_url") or ""))
        compatibility = (
            str(metadata.get("book_code") or "").strip().upper(),
            str(metadata.get("chapter") or ""),
            str(metadata.get("translation") or ""),
            str(metadata.get("translation_version") or ""),
            str(metadata.get("source_name") or ""),
            str(source_url.hostname or "").casefold(),
            str(metadata.get("source_archive_sha256") or ""),
            str(metadata.get("source_dataset_sha256") or ""),
            str(metadata.get("rights_status") or "").casefold(),
            str(metadata.get("rights_basis") or ""),
        )
        groups.setdefault(compatibility, {}).setdefault(reference_key, []).append(entry)

    for verse_map in groups.values():
        if not all(key in verse_map for key in expected_keys):
            continue
        selected: list[Any] = []
        used_source_ids: set[str] = set()
        for key in expected_keys:
            candidates = sorted(
                verse_map[key],
                key=lambda candidate: str(_metadata(candidate).get("source_id") or ""),
            )
            chosen = next(
                (
                    candidate for candidate in candidates
                    if str(_metadata(candidate).get("source_id") or "").strip()
                    and str(_metadata(candidate).get("source_id") or "").strip()
                    not in used_source_ids
                ),
                None,
            )
            if chosen is None:
                break
            used_source_ids.add(str(_metadata(chosen).get("source_id")).strip())
            selected.append(chosen)
        if len(selected) == len(expected_references):
            return selected
    return []


def format_lightweight_web_scripture_context(
    entries: list[Any],
    *,
    passage_reference: str,
) -> str:
    """Serialize supplied WEB verse text with explicit unverified provenance."""
    if not entries:
        return ""
    first = _metadata(entries[0])
    lines = [
        (
            f"[passage_reference={passage_reference};"
            f"retrieval_gate=lightweight_web;verified=false;"
            f"translation={first.get('translation')};"
            f"translation_version={first.get('translation_version')};"
            f"verse_count={len(entries)}]"
        )
    ]
    for entry in entries:
        metadata = _metadata(entry)
        lines.append(
            f"[source_id={metadata.get('source_id')};"
            f"source_type=bible_passage_text;"
            f"scripture_reference={metadata.get('scripture_reference')};"
            f"translation={metadata.get('translation')};"
            f"source_name={metadata.get('source_name')};"
            f"source_url={metadata.get('source_url')};"
            f"retrieval_gate=lightweight_web;verified=false]"
        )
        lines.append(str(getattr(entry, "content", "") or "").strip())
    return "\n".join(lines)


def validate_new_nature_scripture_alignment(
    caption: str,
    knowledge_evidence: list[Any] | None,
) -> dict[str, Any]:
    """Require every New Nature Scripture citation to exist in this run's sources.

    This deterministic consistency check does not verify, approve, promote, or
    otherwise change knowledge-entry trust state. It reads references from the
    already retrieved records, including WEB entries that remain unverified.
    """
    from services.scripture_passage_evidence import (
        _REFERENCE_RE,
        normalize_scripture_reference,
        scripture_verse_references,
    )

    available_verse_keys: set[str] = set()
    available_references: list[str] = []
    for item in knowledge_evidence or []:
        if not isinstance(item, dict):
            continue
        metadata = item.get("metadata")
        if not isinstance(metadata, dict):
            continue
        reference = str(metadata.get("scripture_reference") or "").strip()
        expanded = scripture_verse_references(reference)
        if not expanded:
            continue
        available_references.append(reference)
        available_verse_keys.update(
            normalize_scripture_reference(verse) for verse in expanded
        )

    available_references = list(dict.fromkeys(available_references))
    if not available_verse_keys:
        return {
            "ok": False,
            "reason": "No parseable Scripture verse references were attached to the retrieved evidence.",
            "caption_references": [],
            "available_references": [],
        }

    caption_references = [
        match.group(0).strip()
        for match in _REFERENCE_RE.finditer(str(caption or ""))
    ]
    if not caption_references:
        return {
            "ok": False,
            "reason": "The caption must explicitly identify the retrieved Scripture passage.",
            "caption_references": [],
            "available_references": available_references,
        }

    unsupported_references: list[str] = []
    for reference in caption_references:
        referenced_verses = scripture_verse_references(reference)
        if not referenced_verses or any(
            normalize_scripture_reference(verse) not in available_verse_keys
            for verse in referenced_verses
        ):
            unsupported_references.append(reference)

    if unsupported_references:
        unsupported_labels = ", ".join(dict.fromkeys(unsupported_references))
        available_labels = ", ".join(available_references[:8])
        return {
            "ok": False,
            "reason": (
                f"Caption citation(s) are outside the retrieved passage context: "
                f"{unsupported_labels}. Retrieved references include: {available_labels}."
            ),
            "caption_references": list(dict.fromkeys(caption_references)),
            "available_references": available_references,
            "unsupported_references": list(dict.fromkeys(unsupported_references)),
        }

    return {
        "ok": True,
        "reason": "Every cited Scripture verse is present in the retrieved source context.",
        "caption_references": list(dict.fromkeys(caption_references)),
        "available_references": available_references,
    }


def _scripture_search_query_for_topic(topic: str) -> str:
    """Remove scheduling filler so semantic lookup follows the Scripture theme."""
    original = str(topic or "").strip()
    query = re.sub(
        r"\b(?:for|during)\s+(?:(?:the|this|next|new)\s+)?"
        r"(?:week|day|morning|evening|month|season)\b",
        " ",
        original,
        flags=re.IGNORECASE,
    )
    query = re.sub(
        r"\b(?:this|next|new)\s+(?:week|day|morning|evening)\b",
        " ",
        query,
        flags=re.IGNORECASE,
    )
    query = re.sub(r"\b(?:daily|weekly)\b", " ", query, flags=re.IGNORECASE)
    query = re.sub(r"\s+", " ", query).strip(" -—,:;")
    return query or original


_SCRIPTURE_TOPIC_EXPANSIONS = {
    "encouragement": ("hope", "comfort", "strength", "courage", "refuge", "help", "weary", "fear"),
    "comfort": ("comfort", "sorrow", "weep", "heal", "hope", "refuge"),
    "prayer": ("pray", "prayer", "mercy", "ask", "seek", "help", "petition"),
    "worship": ("praise", "sing", "glory", "bless", "thanks", "thanksgiving"),
    "praise": ("praise", "sing", "glory", "bless", "thanks", "thanksgiving"),
    "faith": ("faith", "trust", "believe", "faithful", "rely"),
    "trust": ("trust", "faith", "believe", "faithful", "rely"),
    "peace": ("peace", "rest", "reconcile", "tranquil", "fear"),
    "stillness": ("still", "quiet", "calm", "silent"),
    "rest": ("rest", "peace", "still", "quiet", "sleep", "weary"),
    "alone": ("forsake", "presence", "with", "help", "comfort", "near"),
    "strength": ("strength", "strengthen", "mighty", "help", "uphold", "weary"),
    "grief": ("comfort", "sorrow", "weep", "heal", "hope"),
}

_SCRIPTURE_SEARCH_STOPWORDS = {
    "the", "and", "for", "with", "from", "this", "that", "you", "your",
    "are", "not", "our", "into", "about", "week", "day", "daily", "new",
    "morning", "evening", "reflection", "general", "christ", "community",
}


def _scripture_primary_term_groups_for_topic(topic: str) -> list[list[str]]:
    """Keep each original topic concept intact during Scripture ranking.

    Synonyms broaden candidate recall, while these groups reward passages
    that cover the topic's distinct concepts rather than one generic keyword.
    """
    query = _scripture_search_query_for_topic(topic)
    source_tokens = [
        token for token in re.findall(r"[a-z0-9]+", query.casefold())
        if len(token) >= 3 and token not in _SCRIPTURE_SEARCH_STOPWORDS
    ]
    groups: list[list[str]] = []
    for token in source_tokens:
        group = [token, *_SCRIPTURE_TOPIC_EXPANSIONS.get(token, ())]
        if token == "stillness" and "still" not in group:
            group.append("still")
        normalized = list(dict.fromkeys(
            item for value in group for item in re.findall(r"[a-z0-9]+", value.casefold())
            if len(item) >= 3
        ))
        if normalized:
            groups.append(normalized)
    return groups[:5]


def _scripture_search_terms_for_topic(topic: str) -> list[str]:
    """Expand a broad editorial topic into a bounded lexical Scripture search."""
    query = _scripture_search_query_for_topic(topic)
    source_tokens = [
        token for token in re.findall(r"[a-z0-9]+", query.casefold())
        if len(token) >= 3 and token not in _SCRIPTURE_SEARCH_STOPWORDS
    ]
    terms: list[str] = []
    for token in source_tokens:
        if token not in terms:
            terms.append(token)
        for synonym in _SCRIPTURE_TOPIC_EXPANSIONS.get(token, ()):
            if synonym not in terms:
                terms.append(synonym)
    return terms[:12]


async def load_new_nature_scripture_context(
    knowledge_base: Any,
    *,
    topic: str,
    workspace_id: str,
    brand_id: str,
) -> dict[str, Any]:
    """Find an exact or locally contextual WEB passage for New Nature."""
    from services.scripture_passage_evidence import (
        _scripture_reference_components,
        normalize_scripture_reference,
        scripture_reference_from_topic,
        scripture_verse_references,
    )

    results: list[Any] = []
    scores: dict[str, Any] = {}

    async def find_entries(references: list[str]) -> list[Any]:
        lookup = getattr(knowledge_base, "find_scripture_entries_by_references", None)
        if not callable(lookup):
            return []
        return await lookup(list(dict.fromkeys(references)))

    requested_reference = scripture_reference_from_topic(topic)
    selected: list[Any] = []
    passage_reference = requested_reference or ""

    if requested_reference:
        reference_parts = _scripture_reference_components(requested_reference)
        if reference_parts is None:
            raise ValueError(
                f"Unable to parse Scripture topic reference: {requested_reference}"
            )
        _book_key, reference_chapter, start_verse, end_verse, reference_book = reference_parts

        if start_verse == end_verse:
            # A single-verse topic is not enough context for detailed teaching.
            # Try a centred five-verse window, then a three-verse window, with
            # shifted variants to accommodate chapter boundaries and omissions.
            candidate_windows: list[tuple[int, int]] = []
            for width, starts in (
                (
                    5,
                    (
                        max(1, start_verse - 2),
                        max(1, start_verse - 4),
                        start_verse,
                    ),
                ),
                (
                    3,
                    (
                        max(1, start_verse - 1),
                        max(1, start_verse - 2),
                        start_verse,
                    ),
                ),
            ):
                for window_start in starts:
                    window = (window_start, window_start + width - 1)
                    if window not in candidate_windows:
                        candidate_windows.append(window)

            for window_start, window_end in candidate_windows:
                context_reference = (
                    f"{reference_book} {reference_chapter}:"
                    f"{window_start}-{window_end}"
                )
                references = scripture_verse_references(context_reference)
                candidates = await find_entries([context_reference, *references])
                selected = collect_lightweight_web_scripture_verse_range(
                    candidates,
                    requested_reference=context_reference,
                    workspace_id=workspace_id,
                    brand_id=brand_id,
                )
                if selected:
                    passage_reference = context_reference
                    break
        else:
            references = scripture_verse_references(requested_reference)
            candidates = await find_entries([requested_reference, *references])
            selected = collect_lightweight_web_scripture_verse_range(
                candidates,
                requested_reference=requested_reference,
                workspace_id=workspace_id,
                brand_id=brand_id,
            )

        if not selected:
            raise ValueError(
                f"No complete lightweight WEB context passage was found for {requested_reference}"
            )
    else:
        # Only run broad semantic search when the topic has no explicit
        # Scripture reference. Explicit references use exact verse retrieval.
        search_query = _scripture_search_query_for_topic(topic)
        search_terms = _scripture_search_terms_for_topic(search_query)
        bounded_search = getattr(knowledge_base, "search_scripture_passages", None)
        if callable(bounded_search):
            # Production uses a tenant-scoped Postgres candidate query. It does
            # not initialise a Python index over the full WEB verse corpus.
            primary_term_groups = _scripture_primary_term_groups_for_topic(search_query)
            try:
                results = await bounded_search(
                    search_terms,
                    top_k=250,
                    primary_term_groups=primary_term_groups,
                )
            except TypeError as exc:
                # Compatibility for older adapters and focused test doubles,
                # without masking TypeErrors raised inside the retrieval call.
                if "primary_term_groups" not in str(exc):
                    raise
                results = await bounded_search(search_terms, top_k=250)
        else:
            # Compatibility for focused test doubles and older adapters only.
            try:
                results = await knowledge_base.search(
                    search_query,
                    top_k=40,
                    doc_type="bible_passage_text",
                    exclude_retrieval_excluded=True,
                )
            except TypeError:
                results = await knowledge_base.search(search_query, top_k=40)
        scores = {
            str(getattr(entry, "id", "")): score
            for entry, score in (results or [])
            if getattr(entry, "id", None) is not None
        }

        eligible_seeds = []
        for entry, score in (results or []):
            if not is_lightweight_web_scripture_passage(
                entry, workspace_id=workspace_id, brand_id=brand_id
            ):
                continue
            metadata = _metadata(entry)
            parts = _scripture_reference_components(
                str(metadata.get("scripture_reference") or "")
            )
            if parts is None:
                continue
            _book_key, chapter, start_verse, end_verse, book = parts
            if start_verse != end_verse:
                continue
            eligible_seeds.append((entry, score, chapter, start_verse, book))

        eligible_seeds.sort(
            key=lambda item: (
                -float(item[1]) if isinstance(item[1], (int, float)) else 0.0,
                str(_metadata(item[0]).get("source_id") or ""),
            )
        )

        lookup_attempts = 0
        for seed, _score, chapter, verse, book in eligible_seeds[:12]:
            # Centre a five-verse window around the best semantic match. Near
            # chapter edges, try shifted windows; use three verses only when a
            # complete five-verse context is unavailable (for example, a
            # documented source omission).
            candidate_windows: list[tuple[int, int]] = []
            for width, starts in (
                (5, (max(1, verse - 2), max(1, verse - 4), verse)),
                (3, (max(1, verse - 1), max(1, verse - 2), verse)),
            ):
                for start in starts:
                    window = (start, start + width - 1)
                    if window not in candidate_windows:
                        candidate_windows.append(window)

            for start, end in candidate_windows:
                if lookup_attempts >= 24:
                    break
                lookup_attempts += 1
                reference = f"{book} {chapter}:{start}-{end}"
                references = scripture_verse_references(reference)
                candidates = await find_entries([reference, *references])
                selected = collect_lightweight_web_scripture_verse_range(
                    candidates,
                    requested_reference=reference,
                    workspace_id=workspace_id,
                    brand_id=brand_id,
                )
                if selected:
                    passage_reference = reference
                    break
            if selected or lookup_attempts >= 24:
                break

        if not selected:
            raise ValueError(
                "No complete lightweight WEB context passage matched the selected topic"
            )

    evidence = []
    for entry in selected:
        metadata = _metadata(entry)
        # retrieval_gate is runtime-only metadata; original KB governance fields
        # remain unchanged and verified remains explicitly false.
        evidence.append({
            "source_id": str(metadata.get("source_id") or ""),
            "text": str(getattr(entry, "content", "") or "").strip(),
            "metadata": {**metadata, "retrieval_gate": "lightweight_web"},
            "score": scores.get(str(getattr(entry, "id", ""))),
            "verified": False,
            "retrieval_gate": "lightweight_web",
        })

    return {
        "passage_reference": passage_reference,
        "translation": WEB_TRANSLATION,
        "translation_version": WEB_TRANSLATION_VERSION,
        "knowledge_context": format_lightweight_web_scripture_context(
            selected, passage_reference=passage_reference
        ),
        "knowledge_evidence": evidence,
        "retrieval_gate": "lightweight_web",
        "verified": False,
    }


__all__ = [
    "WEB_ARCHIVE_URL",
    "WEB_ARCHIVE_SHA256",
    "WEB_DATASET_FILE",
    "WEB_DATASET_SHA256",
    "WEB_DATASET_SIZE_BYTES",
    "WEB_TRANSLATION",
    "WEB_TRANSLATION_ID",
    "WEB_TRANSLATION_VERSION",
    "WEB_SOURCE_NAME",
    "is_new_nature_bible_teaching_brand",
    "is_lightweight_web_scripture_passage",
    "collect_lightweight_web_scripture_verse_range",
    "format_lightweight_web_scripture_context",
    "load_new_nature_scripture_context",
]
