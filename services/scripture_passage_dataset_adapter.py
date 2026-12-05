"""Offline adapter for the New Nature WEB Classic 66-book dataset.

The adapter maps one verse record at a time to the existing non-authoritative
Scripture intake contract. It performs no network access, persistence, review,
attestation, approval, promotion, or publishing action.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlparse

from services.scripture_passage_intake import prepare_scripture_passage_candidate

WEB_TRANSLATION_ID = "WEB"
WEB_TRANSLATION_NAME = "World English Bible Classic"
WEB_EDITION = "2020 stable text edition (as stated in source archive)"
WEB_SOURCE_NAME = "eBible.org — World English Bible Classic"
WEB_ARCHIVE_NAME = "eng-web_html.zip"
WEB_ARCHIVE_URL = "https://ebible.org/Scriptures/eng-web_html.zip"
WEB_SOURCE_HOST = "ebible.org"
WEB_SOURCE_PATH_PREFIX = "/eng-web/"
WEB_RIGHTS_BASIS = (
    "The supplied eBible.org archive copyright.htm states that the World English "
    "Bible is in the public domain and permits copying, publishing, distributing "
    "and quoting it freely. This records the source notice only; KDO rights review "
    "remains not_reviewed."
)

STANDARD_66_BOOK_CODES = (
    "GEN EXO LEV NUM DEU JOS JDG RUT 1SA 2SA 1KI 2KI 1CH 2CH EZR NEH EST JOB "
    "PSA PRO ECC SNG ISA JER LAM EZK DAN HOS JOL AMO OBA JON MIC NAM HAB ZEP "
    "HAG ZEC MAL MAT MRK LUK JHN ACT ROM 1CO 2CO GAL EPH PHP COL 1TH 2TH "
    "1TI 2TI TIT PHM HEB JAS 1PE 2PE 1JN 2JN 3JN JUD REV"
).split()
STANDARD_66_BOOK_NAMES = (
    "Genesis", "Exodus", "Leviticus", "Numbers", "Deuteronomy", "Joshua",
    "Judges", "Ruth", "1 Samuel", "2 Samuel", "1 Kings", "2 Kings",
    "1 Chronicles", "2 Chronicles", "Ezra", "Nehemiah", "Esther", "Job",
    "Psalms", "Proverbs", "Ecclesiastes", "Song of Solomon", "Isaiah",
    "Jeremiah", "Lamentations", "Ezekiel", "Daniel", "Hosea", "Joel",
    "Amos", "Obadiah", "Jonah", "Micah", "Nahum", "Habakkuk",
    "Zephaniah", "Haggai", "Zechariah", "Malachi", "Matthew", "Mark",
    "Luke", "John", "Acts", "Romans", "1 Corinthians", "2 Corinthians",
    "Galatians", "Ephesians", "Philippians", "Colossians",
    "1 Thessalonians", "2 Thessalonians", "1 Timothy", "2 Timothy",
    "Titus", "Philemon", "Hebrews", "James", "1 Peter", "2 Peter",
    "1 John", "2 John", "3 John", "Jude", "Revelation",
)
EXPECTED_DATASET_ROWS = 31_103
EXPECTED_OMISSION_PLACEHOLDERS = 5
EXPECTED_CHAPTERS = 1_189

_PRESENT = "present"
_OMITTED = "verse_number_present_but_text_omitted_in_source_edition"


class ScriptureDatasetAdapterError(ValueError):
    """Raised when a dataset row or file does not match the WEB 66 contract."""


def _require_int(value: Any, field: str, *, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ScriptureDatasetAdapterError(f"{field}_must_be_integer_at_least_{minimum}")
    return value


def _validate_row(row: Any) -> dict[str, Any]:
    if not isinstance(row, dict):
        raise ScriptureDatasetAdapterError("dataset_row_must_be_object")

    required = {
        "schema_version", "translation_id", "translation_name", "edition",
        "language", "testament", "book_order", "book_code", "book_name",
        "chapter", "verse", "reference", "text", "text_status", "source",
    }
    missing = required - set(row)
    if missing:
        raise ScriptureDatasetAdapterError(
            "dataset_fields_missing:" + ",".join(sorted(missing))
        )

    if row["schema_version"] != "1.0":
        raise ScriptureDatasetAdapterError("unsupported_dataset_row_schema")
    if row["translation_id"] != WEB_TRANSLATION_ID:
        raise ScriptureDatasetAdapterError("translation_id_mismatch")
    if row["translation_name"] != WEB_TRANSLATION_NAME:
        raise ScriptureDatasetAdapterError("translation_name_mismatch")
    if row["edition"] != WEB_EDITION:
        raise ScriptureDatasetAdapterError("translation_edition_mismatch")
    if row["language"] != "en":
        raise ScriptureDatasetAdapterError("translation_language_mismatch")
    if row["testament"] not in {"Old Testament", "New Testament"}:
        raise ScriptureDatasetAdapterError("testament_not_in_standard_66")

    book_order = _require_int(row["book_order"], "book_order")
    chapter = _require_int(row["chapter"], "chapter")
    verse = _require_int(row["verse"], "verse")
    book_code = row["book_code"]
    book_name = row["book_name"]
    reference = row["reference"]
    if not isinstance(book_code, str) or not book_code:
        raise ScriptureDatasetAdapterError("book_code_required")
    if book_code not in STANDARD_66_BOOK_CODES:
        raise ScriptureDatasetAdapterError("book_not_in_standard_66")
    if book_order != STANDARD_66_BOOK_CODES.index(book_code) + 1:
        raise ScriptureDatasetAdapterError("book_order_mismatch")
    expected_testament = "Old Testament" if book_order <= 39 else "New Testament"
    if row["testament"] != expected_testament:
        raise ScriptureDatasetAdapterError("testament_book_mismatch")
    if not isinstance(book_name, str) or not book_name.strip():
        raise ScriptureDatasetAdapterError("book_name_required")
    if book_name != STANDARD_66_BOOK_NAMES[book_order - 1]:
        raise ScriptureDatasetAdapterError("book_name_order_mismatch")
    if not isinstance(reference, str) or reference != f"{book_name} {chapter}:{verse}":
        raise ScriptureDatasetAdapterError("scripture_reference_component_mismatch")

    source = row["source"]
    if not isinstance(source, dict):
        raise ScriptureDatasetAdapterError("source_metadata_must_be_object")
    if source.get("archive_name") != WEB_ARCHIVE_NAME:
        raise ScriptureDatasetAdapterError("source_archive_name_mismatch")
    if source.get("archive_url") != WEB_ARCHIVE_URL:
        raise ScriptureDatasetAdapterError("source_archive_url_mismatch")
    archive_file = source.get("archive_file")
    if (
        not isinstance(archive_file, str)
        or not archive_file
        or Path(archive_file).name != archive_file
    ):
        raise ScriptureDatasetAdapterError("source_archive_file_invalid")
    canonical_url = source.get("canonical_url")
    parsed = urlparse(canonical_url if isinstance(canonical_url, str) else "")
    if (
        parsed.scheme != "https"
        or parsed.hostname != WEB_SOURCE_HOST
        or parsed.username
        or parsed.password
        or not parsed.path.startswith(WEB_SOURCE_PATH_PREFIX)
    ):
        raise ScriptureDatasetAdapterError("source_url_outside_ebible_web_collection")

    text_status = row["text_status"]
    content = row["text"]
    if text_status == _PRESENT:
        if not isinstance(content, str) or len(content.strip()) < 10:
            raise ScriptureDatasetAdapterError("present_verse_text_invalid")
    elif text_status == _OMITTED:
        if content is not None:
            raise ScriptureDatasetAdapterError("omitted_source_verse_must_not_have_text")
        source_note = row.get("source_note")
        if not isinstance(source_note, str) or not source_note.strip():
            raise ScriptureDatasetAdapterError("omitted_verse_source_note_required")
    else:
        raise ScriptureDatasetAdapterError("unsupported_verse_text_status")

    return row


def prepare_web66_candidate(
    row: dict[str, Any],
    *,
    workspace_id: str,
    brand_id: str,
) -> dict[str, Any] | None:
    """Map a validated verse to the existing intake envelope; omissions return None.

    A returned candidate is still unverified, unpersisted and non-promotable.
    """
    row = _validate_row(row)
    if row["text_status"] == _OMITTED:
        return None

    source = row["source"]
    archive_file = source["archive_file"]
    source_id = (
        f"ebible:web-classic-2020:{archive_file}:{row['book_code']}:"
        f"{row['chapter']}:{row['verse']}"
    )
    intake_record = {
        "scripture_reference": row["reference"],
        "translation": WEB_TRANSLATION_NAME,
        "translation_version": WEB_EDITION,
        "content": row["text"],
        "source_name": WEB_SOURCE_NAME,
        "source_id": source_id,
        "source_url": source["canonical_url"],
        "rights_status": "public_domain",
        "rights_basis": WEB_RIGHTS_BASIS,
    }
    candidate = prepare_scripture_passage_candidate(
        intake_record,
        workspace_id=workspace_id,
        brand_id=brand_id,
    )
    # Preserve structural fields from the source dataset for later, separately
    # governed indexing; none of these fields grant verification or promotion.
    candidate["metadata"].update({
        "dataset_name": "KDO New Nature — World English Bible Classic (66-book selection)",
        "dataset_version": "1.0.0-preimport",
        "translation_id": WEB_TRANSLATION_ID,
        "book_code": row["book_code"],
        "book_name": row["book_name"],
        "book_order": row["book_order"],
        "testament": row["testament"],
        "chapter": row["chapter"],
        "verse": row["verse"],
        "source_archive_name": WEB_ARCHIVE_NAME,
        "source_archive_file": archive_file,
    })
    return candidate


def validate_web66_dataset(
    dataset_path: str | Path,
    *,
    expected_book_codes: tuple[str, ...] | list[str] = STANDARD_66_BOOK_CODES,
    expected_rows: int = EXPECTED_DATASET_ROWS,
    expected_omissions: int = EXPECTED_OMISSION_PLACEHOLDERS,
    expected_chapters: int = EXPECTED_CHAPTERS,
) -> dict[str, int]:
    """Validate the complete JSONL corpus before any candidate export begins."""
    path = Path(dataset_path)
    if not path.is_file():
        raise ScriptureDatasetAdapterError("dataset_file_not_found")

    book_codes_seen: list[str] = []
    references_seen: set[str] = set()
    previous_position: tuple[int, int, int] | None = None
    row_count = populated_count = omission_count = 0
    chapter_keys: set[tuple[str, int]] = set()

    with path.open("r", encoding="utf-8") as handle:
        for line_number, raw_line in enumerate(handle, start=1):
            if not raw_line.strip():
                continue
            try:
                row = _validate_row(json.loads(raw_line))
            except (json.JSONDecodeError, ScriptureDatasetAdapterError) as exc:
                raise ScriptureDatasetAdapterError(
                    f"dataset_line_{line_number}:{exc}"
                ) from exc

            row_count += 1
            code = row["book_code"]
            if not book_codes_seen or book_codes_seen[-1] != code:
                if code in book_codes_seen:
                    raise ScriptureDatasetAdapterError("book_order_not_contiguous")
                book_codes_seen.append(code)
            position = (row["book_order"], row["chapter"], row["verse"])
            if previous_position is not None and position <= previous_position:
                raise ScriptureDatasetAdapterError("verse_records_not_strictly_ordered")
            previous_position = position
            reference_key = row["reference"].casefold()
            if reference_key in references_seen:
                raise ScriptureDatasetAdapterError("duplicate_scripture_reference")
            references_seen.add(reference_key)
            chapter_keys.add((code, row["chapter"]))

            if row["text_status"] == _PRESENT:
                populated_count += 1
            else:
                omission_count += 1

    if tuple(book_codes_seen) != tuple(expected_book_codes):
        raise ScriptureDatasetAdapterError("dataset_does_not_match_expected_book_collection")
    if row_count != expected_rows:
        raise ScriptureDatasetAdapterError("dataset_record_count_mismatch")
    if omission_count != expected_omissions:
        raise ScriptureDatasetAdapterError("dataset_omission_count_mismatch")
    if populated_count + omission_count != row_count:
        raise ScriptureDatasetAdapterError("dataset_text_count_mismatch")
    if len(chapter_keys) != expected_chapters:
        raise ScriptureDatasetAdapterError("dataset_chapter_count_mismatch")

    return {
        "books": len(book_codes_seen),
        "rows": row_count,
        "populated_verses": populated_count,
        "omission_placeholders": omission_count,
        "chapters": len(chapter_keys),
    }


def iter_web66_candidate_envelopes(
    dataset_path: str | Path,
    *,
    workspace_id: str,
    brand_id: str,
) -> Iterator[dict[str, Any]]:
    """Yield all verse candidate envelopes after strict whole-dataset validation."""
    validate_web66_dataset(dataset_path)
    with Path(dataset_path).open("r", encoding="utf-8") as handle:
        for line_number, raw_line in enumerate(handle, start=1):
            if not raw_line.strip():
                continue
            try:
                row = json.loads(raw_line)
                candidate = prepare_web66_candidate(
                    row,
                    workspace_id=workspace_id,
                    brand_id=brand_id,
                )
            except (json.JSONDecodeError, ScriptureDatasetAdapterError) as exc:
                raise ScriptureDatasetAdapterError(
                    f"dataset_line_{line_number}:{exc}"
                ) from exc
            if candidate is not None:
                yield candidate


__all__ = [
    "ScriptureDatasetAdapterError",
    "STANDARD_66_BOOK_CODES",
    "prepare_web66_candidate",
    "validate_web66_dataset",
    "iter_web66_candidate_envelopes",
]
