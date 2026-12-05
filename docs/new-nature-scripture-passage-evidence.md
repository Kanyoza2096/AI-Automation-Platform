# New Nature Scripture passage evidence contract

## Purpose

New Nature in Christ Community is being configured as a balanced Facebook teaching and devotional page. Detailed passage explanation must be grounded in the biblical text and its context, not merely in a devotional reflection that cites a verse.

This document distinguishes source rights, source provenance, database persistence, evidence review, promotion, retrieval, and publication. They are separate states and must not be conflated.

## Selected translation and source rights

The selected translation is the **World English Bible Classic (WEB)**, using the eBible.org HTML distribution `eng-web_html.zip`. Its source copyright notice identifies the text as the **2020 stable text edition**. The archive manifest reports that the HTML files were generated on **24 November 2026** from source files dated **24 November 2026**; that is the distribution-generation date, not a change to the stated 2020 text-edition label.

Source-rights references:

- Official eBible.org rights page: https://ebible.org/eng-web/copyright.htm
- Source archive: https://ebible.org/Scriptures/eng-web_html.zip
- Corroborating archived copy of the source notice: https://github.com/BibleNLP/ebible/blob/2bde52b4c2cfd7056cf4ed07c48969647df79744/metadata/licenses/eng-eng-web-copr.htm

The source notice expressly states that the World English Bible is in the **public domain** and permits copying, publishing, distributing, redistributing, selling, quoting, posting online, reproducing, preaching, teaching from, and otherwise using the text. Its stated permission has no geographic restriction and expressly contemplates commercial and online uses.

The source notice also identifies **“World English Bible” as a trademark of eBible.org** and says that wording changed from the source text must not continue to be called the World English Bible. Therefore:

- Keep the Bible wording verbatim.
- Identify the source accurately as World English Bible (WEB), 2020 stable text edition, eBible.org; do not imply KDO owns the translation or its name.
- This assessment covers verse text only. It does not clear introductions, commentary, illustrations, formatting, site design, or other third-party material.
- A source attribution is recommended for transparent provenance, although the cited public-domain statement does not make attribution a condition of reuse.

**Determination:** the source's express public-domain dedication and permission statement establish a source-rights basis for KDO to store, retrieve, quote, teach from, and publish verbatim WEB verse text, including online and commercial contexts, subject to the trademark and no-altered-text conditions above. This is a documented source-rights assessment, not a legal opinion from Malawian counsel. Obtain local counsel if a formal Malawi-specific legal opinion is required.

Suggested attribution:

> Scripture quotations are from the World English Bible (WEB), 2020 stable text edition, eBible.org. The World English Bible is in the public domain.

The source-rights conclusion does **not** itself create a trusted source snapshot, approve an evidence review, set `verified=true`, promote database entries, or authorize a post.

## Canonical 66-book dataset and provenance

Only the standard 66-book Protestant canon was selected: 39 Old Testament books and 27 New Testament books. Additional collection books and prefatory/supplemental material were excluded. The extract contains verse text only; footnotes, headings, and navigation were excluded. Five source-marked verse-number omissions remain omitted and were not reconstructed.

Dataset validation:

- 66 books and 1,189 chapters.
- 31,103 verse-number records.
- 31,098 populated verse texts and five source-marked omission placeholders.
- The adapter's whole-dataset validator checks canonical book order, chapter count, unique references, strict verse ordering, edition identity, and source URL structure.

Recorded checksums:

| Artifact | SHA-256 | Size / scope |
|---|---|---|
| Source archive `eng-web_html.zip` | `0d26cb5c41cc53b928ff333b85635170c760beb14030ad7955ffb1d534a62d71` | Recorded in both retained `manifest.json` and `kdo_web66_adapter_validation_report.json` |
| Derived `web_classic_66_verses.jsonl` | `12d6c06e67b98d93cc84544f38fef589c980584ed8a5ffc7782ad965f224614c` | 20,752,372 bytes; 31,103 lines |

The source-archive digest is the value recorded in the retained manifest and validation report and previously checked during the archive preparation/import work. The original ZIP is not currently present among the accessible Library files for a fresh binary re-hash in this session; compare any newly obtained copy with the recorded digest before reprocessing. The derived JSONL checksum above was independently recomputed from the exact retained Library file during this acceptance pass.

Each imported knowledge row retains its source archive name, source chapter filename, chapter-page URL, edition, dataset name/version, and per-passage content hash. The provenance repair also added these dataset-level identifiers to all 31,098 rows:

- `source_archive_sha256`
- `source_archive_url`
- `source_dataset_file`
- `source_dataset_sha256`
- `source_dataset_size_bytes`
- `source_html_generated_date`

The same source archive and derived dataset checksum values are attached to each candidate row so the rows can be traced back to the prepared corpus without relying on an external filename alone.

## Passage record shape and evidence qualification

A Bible passage entry uses:

- `doc_type=bible_passage_text`
- `metadata.source_type=bible_passage_text`
- `metadata.scripture_reference`: explicit book, chapter, and verse.
- `metadata.translation` and `metadata.translation_version`.
- `metadata.source_name`, stable `source_id`, HTTPS `source_url`, source archive identity, and dataset checksums.
- `metadata.rights_status=public_domain` and a concrete `metadata.rights_basis` derived from the source notice.
- `metadata.passage_text_sha256`: SHA-256 of the exact text stored in `content`.

The dataset adapter prepares one non-authoritative candidate per populated verse. It performs no network fetch, database write, trusted snapshot, review, approval, promotion, or publishing action. The production insert was a separate, explicitly authorized operation.

A passage qualifies for Scripture retrieval only when the existing governed evidence process has supplied all required fields and the server-side verifier confirms:

- Exact brand and workspace ownership.
- Bible passage source type, explicit reference, translation, and edition.
- HTTPS source identity, stable source ID, and acceptable rights status/basis.
- Content hash agreement.
- Evidence-review case ID, reviewer, and review timestamp.
- Valid HMAC source-snapshot attestation for the same workspace, source ID, URL, trust class, and captured passage content.

A caller-supplied `verified=true` flag by itself is insufficient. The retrieval helper is read-only and never approves, verifies, signs, or promotes a row.

## Retrieval behaviour

The exact-reference lookup is tenant-scoped and independent of vector top-k ordering. A complete multi-verse passage can be retrieved in either of two ways:

1. An exact whole-passage record independently passes the existing verifier; or
2. A bounded same-chapter range of up to 50 verses is assembled all-or-nothing from individual verse records, each of which independently passes the verifier.

Range aggregation requires complete verse coverage, distinct source IDs, and consistent book/chapter, translation/version, source name, rights status/basis, trust class, and source host. Missing, stale, forged, unpromoted, duplicate-ID, mixed-provenance, cross-chapter, or oversized requests return no aggregated Scripture evidence. The helper does not create or persist a synthetic passage record.

The promoted-evidence workflow preserves each verse's own reference and provenance and continues to require the strict verifier. New Nature also has a separate, brand-scoped lightweight WEB path for the 31,098 imported candidate rows: it checks exact archive/dataset digests, source ID and chapter locator, source URL, tenant binding, per-entry content hash, and the existing lightweight integrity report. It does not change verified=false, approval/publishing authority=false, rights_review_status=not_reviewed, trusted_source_capture_status=not_captured, or evidence_review_status=not_submitted. The resulting passage may be used for close reading of the supplied WEB wording and its immediate verse sequence, but it is never described as KDO-verified or promoted and cannot support unrelated historical, linguistic, numerical, or empirical claims.

## Existing Spurgeon corpus

The existing 732 Spurgeon *Morning and Evening* entries remain devotional commentary. They are not reclassified as Bible translation text and are not included in the verified Scripture evidence set.

When a matching reflection is available, it remains labelled as unverified devotional commentary with its source and referenced Scripture. It is never treated as the biblical text. The New Nature detailed teaching path does not use commentary as a substitute for a missing WEB passage; commentary-only retrieval fails closed rather than generating a generic Scripture post.

## Current production database state — 2026-12-05

The authorized New Nature WEB dataset is present in the KDO production database under workspace `ws-e6eb6528d5b9` and brand `brand-f762c6f893b1`.

The post-import provenance update affected exactly **31,098** rows and did not change governance status:

| State | Rows |
|---|---:|
| Imported candidate verse records | 31,098 |
| Distinct stable source IDs | 31,098 |
| Archive checksum attached | 31,098 |
| Derived dataset checksum attached | 31,098 |
| Still unverified | 31,098 |
| Rights review status still `not_reviewed` | 31,098 |
| Trusted source capture still `not_captured` | 31,098 |
| Evidence review still `not_submitted` | 31,098 |
| Verified / promoted | 0 |

The earlier content-integrity audit also found 31,098 non-empty passages with matching per-passage hashes, covering all 66 books and 1,189 book/chapter pairs. Lightweight integrity checks are not evidence approval and do not establish trust.

The `rights_status=public_domain` field records the source-rights basis. The separate workflow field `rights_review_status=not_reviewed` remains unchanged because trusted source capture and the governed evidence-review process have not run.

## New Nature teaching and workflow boundaries

The production brand row continues to store `style_category=devotional`; no brand-setting mutation was made. PromptBuilder applies the balanced Bible-teaching registry guide at runtime when it sees the exact New Nature name/slug, and the registry merges the existing custom brand guidance. Other brands continue to obey their explicit style selector. Single-verse topics are expanded to a complete five-verse context window where possible, with a complete three-verse window as a fallback; an incomplete window is not presented as context. For New Nature, both the scheduled workflow and the manual AI-generation route now use the same KnowledgeContextStep and receives the recent eight New Nature posts as untrusted anti-repetition context. The route first tries the lightweight WEB corpus and, where available, falls back only to genuinely promoted Scripture evidence through the unchanged strict verifier. If neither source path yields a complete passage, generation stops; it does not fall back to generic encouragement. The prompt can explain the actual supplied WEB passage in detail while explicitly preserving its unverified/unpromoted state, distinguishes textual observation from interpretation and application, avoids unsupported background claims, and ends declaratively rather than with a question. Existing brand-specific anti-repetition guidance is preserved.

The workflow tests cover:

- A valid promoted passage with signed source snapshot.
- Rejection of a verified flag without the required attestation and review fields.
- Rejection of cross-workspace and wrong-brand records.
- Complete versus incomplete multi-verse ranges.
- Mixed edition and trust-class rejection.
- Tenant-scoped exact Scripture lookup.
- End-to-end `KnowledgeContextStep` construction of a complete passage range.
- Spurgeon commentary remaining `verified=false` and labelled as commentary.
- Retrieval-excluded Spurgeon entries remaining out of context.
- Lightweight WEB entry eligibility, provenance/hash checks, complete-range assembly, and rejection of mixed or incomplete ranges.
- New Nature scheduled and manual routes sharing the same Scripture context step.
- Commentary-only or source-missing New Nature context failing closed.
- Lightweight WEB prompt instructions allowing close reading without claiming KDO verification.
- Other brands retaining their existing retrieval and prompt gates.

PR #539 (offline 66-book adapter) and PR #540 (governed exact/range retrieval) are merged. The five hosted workflows for the range-retrieval head completed successfully: Prompt Builder Workspace Scope Tests, Knowledge Indexing Regression Tests, Backend GitHub Connector Contract CI, Post Workflow Evidence Gate Tests, and Verified Evidence Prompt Context Tests.

## Governance and publishing boundaries

The evidence system remains in lightweight mode. Full review, trusted-source capture, and promotion write paths remain unavailable while that mode is configured. This work does not switch the mode, modify HMAC secrets or trusted-domain configuration, bypass a review, activate a disabled gate, change brand status or schedules, deploy services, or publish a test post.

**Current acceptance position:** source-rights basis and dataset provenance are documented; candidate rows are imported and checksummed; the New Nature-only lightweight retrieval path can use the retained WEB text for passage-level close reading without changing any governance state. The corpus is **still not KDO-verified, evidence-reviewed, approved, or promoted** and must never be described that way. The strict promoted-evidence verifier remains unchanged for other brands and for promoted New Nature sources. This code change does not activate the full evidence-review gate, deploy services, alter publishing settings, or publish a test post.
