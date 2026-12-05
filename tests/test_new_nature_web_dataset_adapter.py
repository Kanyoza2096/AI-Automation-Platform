import json

import pytest

from services.scripture_passage_dataset_adapter import (
    ScriptureDatasetAdapterError,
    prepare_web66_candidate,
    validate_web66_dataset,
)


def _row(**overrides):
    row = {
        "schema_version": "1.0",
        "translation_id": "WEB",
        "translation_name": "World English Bible Classic",
        "edition": "2020 stable text edition (as stated in source archive)",
        "language": "en",
        "testament": "Old Testament",
        "book_order": 1,
        "book_code": "GEN",
        "book_name": "Genesis",
        "chapter": 1,
        "verse": 1,
        "reference": "Genesis 1:1",
        "text": "In the beginning, God created the heavens and the earth.",
        "text_status": "present",
        "source": {
            "archive_file": "GEN01.htm",
            "canonical_url": "https://ebible.org/eng-web/GEN01.htm",
            "archive_name": "eng-web_html.zip",
            "archive_url": "https://ebible.org/Scriptures/eng-web_html.zip",
        },
    }
    row.update(overrides)
    return row


def test_adapter_maps_web_verse_into_existing_quarantined_intake_contract():
    candidate = prepare_web66_candidate(
        _row(), workspace_id="ws-new-nature-test", brand_id="brand-new-nature-test"
    )

    assert candidate["doc_type"] == "bible_passage_text"
    assert candidate["workspace_id"] == "ws-new-nature-test"
    assert candidate["brand_id"] == "brand-new-nature-test"
    assert candidate["content"] == _row()["text"]
    metadata = candidate["metadata"]
    assert metadata["scripture_reference"] == "Genesis 1:1"
    assert metadata["translation"] == "World English Bible Classic"
    assert metadata["translation_version"] == "2020 stable text edition (as stated in source archive)"
    assert metadata["source_id"] == "ebible:web-classic-2020:GEN01.htm:GEN:1:1"
    assert metadata["rights_status"] == "public_domain"
    assert "copyright.htm states" in metadata["rights_basis"]
    assert metadata["rights_review_status"] == "not_reviewed"
    assert metadata["trusted_source_capture_status"] == "not_captured"
    assert metadata["evidence_review_status"] == "not_submitted"
    assert metadata["verified"] is False
    assert metadata["approval_granted"] is False
    assert metadata["publishing_evidence_authorized"] is False
    assert metadata["book_code"] == "GEN"
    assert metadata["chapter"] == 1
    assert metadata["verse"] == 1
    assert candidate["disposition"] == {
        "persisted": False,
        "source_fetched": False,
        "snapshot_signed": False,
        "review_created": False,
        "approved": False,
        "promoted": False,
        "publishing_authorized": False,
    }


def test_source_marked_omission_is_preserved_as_non_candidate():
    row = _row(
        testament="New Testament",
        book_order=42,
        book_code="LUK",
        book_name="Luke",
        chapter=17,
        verse=36,
        reference="Luke 17:36",
        text=None,
        text_status="verse_number_present_but_text_omitted_in_source_edition",
        source={
            "archive_file": "LUK17.htm",
            "canonical_url": "https://ebible.org/eng-web/LUK17.htm",
            "archive_name": "eng-web_html.zip",
            "archive_url": "https://ebible.org/Scriptures/eng-web_html.zip",
        },
        source_note="Some Greek manuscripts add the verse text.",
    )
    assert prepare_web66_candidate(
        row, workspace_id="ws-new-nature-test", brand_id="brand-new-nature-test"
    ) is None


def test_adapter_rejects_non_66_book_and_tampered_source_locator():
    with pytest.raises(ScriptureDatasetAdapterError, match="standard_66"):
        prepare_web66_candidate(
            _row(book_code="TOB", book_order=67, book_name="Tobit", reference="Tobit 1:1"),
            workspace_id="ws-new-nature-test",
            brand_id="brand-new-nature-test",
        )

    with pytest.raises(ScriptureDatasetAdapterError, match="source_url"):
        prepare_web66_candidate(
            _row(source={
                "archive_file": "GEN01.htm",
                "canonical_url": "https://not-ebible.example/GEN01.htm",
                "archive_name": "eng-web_html.zip",
                "archive_url": "https://ebible.org/Scriptures/eng-web_html.zip",
            }),
            workspace_id="ws-new-nature-test",
            brand_id="brand-new-nature-test",
        )


def test_adapter_rejects_tenant_or_reference_component_tampering():
    with pytest.raises(ValueError, match="trusted_workspace_binding"):
        prepare_web66_candidate(
            _row(), workspace_id="platform", brand_id="brand-new-nature-test"
        )
    with pytest.raises(ScriptureDatasetAdapterError, match="reference_component"):
        prepare_web66_candidate(
            _row(reference="John 1:1"),
            workspace_id="ws-new-nature-test",
            brand_id="brand-new-nature-test",
        )


def test_candidate_ids_are_deterministic_and_verse_specific():
    first = prepare_web66_candidate(
        _row(), workspace_id="ws-new-nature-test", brand_id="brand-new-nature-test"
    )
    same = prepare_web66_candidate(
        _row(), workspace_id="ws-new-nature-test", brand_id="brand-new-nature-test"
    )
    different = prepare_web66_candidate(
        _row(verse=2, reference="Genesis 1:2", text="The earth was formless and empty."),
        workspace_id="ws-new-nature-test",
        brand_id="brand-new-nature-test",
    )
    assert first["candidate_id"] == same["candidate_id"]
    assert first["candidate_id"] != different["candidate_id"]


def test_dataset_validator_accepts_small_explicit_fixture(tmp_path):
    path = tmp_path / "mini.jsonl"
    path.write_text(json.dumps(_row()) + "\n", encoding="utf-8")

    stats = validate_web66_dataset(
        path,
        expected_book_codes=["GEN"],
        expected_rows=1,
        expected_omissions=0,
        expected_chapters=1,
    )
    assert stats == {
        "books": 1,
        "rows": 1,
        "populated_verses": 1,
        "omission_placeholders": 0,
        "chapters": 1,
    }


def test_dataset_validator_rejects_duplicate_or_out_of_order_verses(tmp_path):
    row = _row()
    path = tmp_path / "duplicate.jsonl"
    path.write_text(json.dumps(row) + "\n" + json.dumps(row) + "\n", encoding="utf-8")
    with pytest.raises(ScriptureDatasetAdapterError, match="not_strictly_ordered|duplicate"):
        validate_web66_dataset(
            path,
            expected_book_codes=["GEN"],
            expected_rows=2,
            expected_omissions=0,
            expected_chapters=1,
        )
