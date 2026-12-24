"""Citation extraction must not confuse service times with Scripture references."""

from services.new_nature_scripture_context import (
    validate_new_nature_scripture_alignment,
)
from services.scripture_passage_evidence import (
    scripture_reference_from_topic,
    scripture_verse_references,
)


def test_service_times_are_not_extracted_as_scripture_references():
    for text in (
        "Join us at 7:00 for worship.",
        "Service times 9:00 and 11:30.",
        "We meet at 18:00 on Sunday.",
        "Available from 8:00 to 5:00.",
        "A word for today 7:30",
        "Our topic this week 16:26",
    ):
        assert scripture_reference_from_topic(text) is None, text
        assert scripture_verse_references(text) == [], text


def test_real_references_are_still_extracted():
    assert scripture_reference_from_topic("1 Kings 16:26 - Bible passage study") == (
        "1 Kings 16:26"
    )
    assert scripture_reference_from_topic("Read 1 Thessalonians 5:17 today") == (
        "1 Thessalonians 5:17"
    )
    assert scripture_reference_from_topic("Song of Solomon 2:1") == (
        "Song of Solomon 2:1"
    )


def test_common_book_aliases_canonicalise_for_comparison():
    assert scripture_verse_references("Psalm 23:1") == ["Psalms 23:1"]
    assert scripture_verse_references("Song of Songs 2:1") == [
        "Song of Solomon 2:1"
    ]


def test_alignment_ignores_times_but_keeps_citation_strictness():
    evidence = [
        {
            "source_id": f"web:1-kings-16-{verse}",
            "metadata": {"scripture_reference": f"1 Kings 16:{verse}"},
        }
        for verse in (26, 27, 28)
    ]

    aligned = validate_new_nature_scripture_alignment(
        "Join us at 7:00 for worship. 1 Kings 16:26 shows the pattern.",
        evidence,
    )
    assert aligned["ok"] is True
    assert aligned["caption_references"] == ["1 Kings 16:26"]

    unsupported = validate_new_nature_scripture_alignment(
        "Join us at 7:00. 1 Kings 16:29 is a different passage.",
        evidence,
    )
    assert unsupported["ok"] is False
    assert unsupported["unsupported_references"] == ["1 Kings 16:29"]

    time_only = validate_new_nature_scripture_alignment(
        "Join us at 7:00 and 18:00 this Sunday.",
        evidence,
    )
    assert time_only["ok"] is False
    assert time_only["caption_references"] == []
    assert "explicitly identify" in time_only["reason"]


def test_real_out_of_range_reference_is_still_rejected():
    """The reported 1 Kings 16:26 case stays rejected when it is not retrieved."""
    evidence = [
        {
            "source_id": f"web:1-kings-16-{verse}",
            "metadata": {"scripture_reference": f"1 Kings 16:{verse}"},
        }
        for verse in (29, 30, 31)
    ]
    result = validate_new_nature_scripture_alignment(
        "1 Kings 16:26 warns against following worthless idols.",
        evidence,
    )
    assert result["ok"] is False
    assert result["unsupported_references"] == ["1 Kings 16:26"]
