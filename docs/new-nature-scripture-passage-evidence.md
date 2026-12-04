# New Nature Scripture passage evidence contract

## Purpose

New Nature in Christ Community is being redesigned as a balanced Facebook teaching and devotional page. Detailed passage explanation must be grounded in the biblical text and its context, not merely in a devotional reflection that cites a verse.

The existing New Nature knowledge corpus contains 732 Spurgeon *Morning and Evening* reflections. Their current production metadata identifies `source=spurgeon_morneve`, while `source_type`, `verified`, translation, and canonical source URL are absent. These records remain devotional commentary. They are not reclassified as Bible translation text.

## Selected initial translation

The selected initial translation for New Nature in Christ Community is the **World English Bible (WEB)**. This records the editorial/source choice only; it does not certify a particular digital edition, source host, licence, territory, or permission to reproduce the text.

For each future candidate, the exact WEB edition/revision and the actual source file or page must be identified in the passage metadata. The selected translation name must not be used as a substitute for a source URL, stable source ID, edition/version, or passage-level content hash.

**Rights remain on hold.** Public-domain or reuse claims must be checked against the exact WEB text edition and source distribution, including whether the claim covers the intended territories (including Malawi), online publication, storage, quotation, redistribution, and any attribution requirements. Exclude introductions, notes, commentary, formatting, and other supplemental material unless their rights are independently established. A submitter's rights_status and rights_basis remain assertions only; they do not change rights_review_status=not_reviewed.

Until a responsible rights review has documented the applicable basis for the exact edition and intended use, do not fetch or import WEB text, persist passage candidates, or treat WEB as approved/promoted evidence. The existing evidence-review controls remain authoritative and disabled gates remain untouched.

## Passage record shape

A future passage-text knowledge entry uses:

- `doc_type=bible_passage_text`
- `metadata.source_type=bible_passage_text`
- `metadata.scripture_reference`: explicit book, chapter, and verse range.
- `metadata.translation` and `metadata.translation_version`: named translation and edition/version.
- `metadata.source_name`, `source_id`, and HTTPS `source_url`: stable source attribution.
- `metadata.rights_status`: one of `public_domain`, `licensed`, or `permission_granted`.
- `metadata.rights_basis`: a concrete explanation of the permitted edition, territory, licence or permission.
- `metadata.passage_text_sha256`: SHA-256 of the exact passage text stored in `content`.

Store only text that the organisation is entitled to reproduce. A public-domain statement about an underlying historical text does not automatically clear a modern electronic edition, formatting, annotations, or every jurisdiction. Do not assume that one translation's rights apply to another.

## Promotion required before detailed exposition

The retrieval adapter `services/scripture_passage_evidence.py` deliberately requires more than a caller-supplied `verified=true` value. The record must also carry:

- The database promotion fields `evidence_review_case_id`, `evidence_reviewed_by`, `evidence_reviewed_at`, and `evidence_content_sha256`, with the content hash matching the current passage.
- A valid HMAC source snapshot created by trusted server-side ingestion for the same workspace, source ID, source URL, and trust class.
- An explicit translation/version, source attribution, HTTPS source URL, and rights basis.
- A matching passage reference when the requested topic specifies one.
- Exact brand and workspace ownership.

The helper is read-only. It does not create review cases, approve sources, write `verified`, promote entries, or change the existing knowledge evidence governance mode.

## Existing corpus handling

The 732 Spurgeon reflections are retained as `verified=false` devotional commentary in the Bible-teaching prompt context, clearly labelled with their original source, date/time and referenced Scripture. They are not included in the semantic evidence set and do not count toward the passage-source gate.

A detailed exposition is enabled only when an exact, promoted Bible passage record is retrieved. If only devotional commentary or an isolated reference is available, the prompt gate permits a limited devotional reflection and prohibits pretending that a full verse-by-verse explanation has been established.

## Current operational limitation

The knowledge evidence system is configured in lightweight mode. In that mode the review/promotion write endpoints remain disabled; lightweight checks never approve evidence or set `verified=true`. This P1 change intentionally does not switch that mode, bypass it, or modify the P0 governance foundation.

Therefore, this integration is ready to consume passage records once they have passed the existing source-review and promotion process, but it does not claim that any New Nature passage has already been imported or approved. No Bible text is added by this code change.

## Workspace and publishing boundaries

Passage retrieval uses the existing `KnowledgeBase` instance bound to the brand and workspace. A record from another brand/workspace is rejected. This change does not modify the brand status, posting schedule, Facebook connection, publishing switch, or Action Kernel path. It does not create, preview, or publish a test post.


## Non-authoritative Scripture intake boundary

`services/scripture_passage_intake.py` prepares a passage candidate from a
caller-supplied record without interacting with the knowledge repository or any
review/promotion endpoint. Workspace and brand IDs are supplied separately by
trusted server-side context; they are not accepted from the candidate payload.
The intake contract requires an explicit book/chapter/verse reference, named
translation and edition, passage text, stable source identity, HTTPS source
locator, and a rights assertion with a specific basis.

A successful intake result is **not evidence approval**. In particular:

- The rights statement is marked `rights_review_status=not_reviewed`; it is a
  submitter assertion, not a legal conclusion or permission grant.
- The source is marked `trusted_source_capture_status=not_captured`; the URL
  has not been fetched or authenticated.
- Review is marked `evidence_review_status=not_submitted`.
- `verified`, `approval_granted`, and
  `publishing_evidence_authorized` are explicitly false.
- The result records `persisted=false`, `snapshot_signed=false`,
  `approved=false`, and `promoted=false`.
- Unknown payload fields are rejected, including caller-supplied governance,
  attestation, approval, and promotion fields.

This is a deterministic candidate-preparation contract only. It does not fetch
external URLs, sign snapshots, write Supabase rows, call the review service,
create migrations, enqueue work, or activate a pipeline gate. A candidate
cannot qualify for passage retrieval until the existing independently governed
evidence process has legitimately produced the required provenance and
promotion record. No gate is enabled by this intake implementation.
