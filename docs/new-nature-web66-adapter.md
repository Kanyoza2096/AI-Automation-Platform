# New Nature WEB Classic 66-book dataset adapter

## Purpose

`services/scripture_passage_dataset_adapter.py` maps the prepared New Nature
World English Bible Classic (WEB) 66-book JSONL corpus to the existing
`services/scripture_passage_intake.prepare_scripture_passage_candidate`
contract. Each populated verse is represented as one explicit book/chapter/
verse candidate. The five source-marked verse-number placeholders are retained
in the source dataset and intentionally do not become candidate records.

## Source and scope

The adapter accepts only the supplied eBible.org WEB Classic archive identity:

- Translation: World English Bible Classic (`WEB`)
- Edition: 2020 stable text edition, as stated in the source archive
- Source archive: `eng-web_html.zip`
- Source archive URL: `https://ebible.org/Scriptures/eng-web_html.zip`
- Passage page URLs: HTTPS on `ebible.org`, under `/eng-web/`
- Scope: the standard 66-book Protestant collection, in canonical order
- Dataset validation: 31,103 verse-number records across 1,189 chapters; 31,098
  populated verse texts and five source-marked omission placeholders

Additional books in the full ecumenical source archive are rejected by the
adapter and are not converted into candidates.

## Mapping to the KDO intake contract

Each populated verse maps to the existing required intake fields:

| Intake field | WEB 66 adapter mapping |
|---|---|
| `scripture_reference` | e.g. `Genesis 1:1` |
| `translation` | `World English Bible Classic` |
| `translation_version` | Source-stated 2020 stable text edition |
| `content` | Exact extracted verse text |
| `source_name` | `eBible.org — World English Bible Classic` |
| `source_id` | Stable source archive/chapter/book/chapter/verse identifier |
| `source_url` | Canonical chapter page URL from the archive |
| `rights_status` | `public_domain` as a submitter/source-notice claim |
| `rights_basis` | Records the supplied `copyright.htm` statement, while explicitly retaining the KDO rights-review hold |

Book code/name/order, testament, chapter and verse are retained as additional
candidate metadata. Dataset provenance is not represented as a signed source
snapshot or a verified record.

## Safety and execution boundaries

This is an offline adapter. It does not:

- fetch source URLs or make network requests;
- connect to Supabase or a KDO endpoint;
- insert, update, delete, or upsert knowledge-base records;
- sign or create a trusted source snapshot;
- create an evidence review case or invoke a review endpoint;
- change `rights_review_status=not_reviewed`;
- set `verified`, `approval_granted`, or `publishing_evidence_authorized` to true;
- approve, promote, or authorize publication;
- enable or modify any runtime gate, brand status, or schedule.

The rights basis is merely a faithful record of the copyright notice included in
the supplied archive. The intake contract deliberately leaves rights review
`not_reviewed`; a source notice is not a KDO approval or Malawi-specific legal
opinion. Likewise, a candidate's source URL has not been fetched or
independently authenticated (`trusted_source_capture_status=not_captured`).

## Offline dry-run

From a backend checkout with the prepared `web_classic_66_verses.jsonl` file:

```bash
python scripts/prepare_new_nature_web_66_candidates.py \
  --input /path/to/web_classic_66_verses.jsonl \
  --workspace-id <trusted-workspace-id> \
  --brand-id <trusted-brand-id> \
  --dry-run
```

The command validates the entire corpus, exercises the existing intake
contract for every populated verse, and prints the candidate count. It does
not write an output file or touch KDO services.

To export non-authoritative candidate envelopes locally, replace `--dry-run`
with `--output /path/to/web_classic_66_candidates.jsonl`. Existing output files
are not overwritten unless `--force` is supplied. The export is still only a
local preparation artifact; it is not an import instruction or authority to
write the database.

## Retrieval compatibility and current status

The adapter itself remains an offline **candidate-preparation** tool and emits
one candidate per populated verse, for example `John 3:1`. It does not create
range records or perform retrieval. The separate retrieval implementation in
`services/scripture_passage_evidence.py` and
`workflows/post_workflow.py` now supports:

- Exact whole-passage records that independently pass the existing promoted
  Scripture verifier.
- Complete same-chapter ranges of up to 50 verses assembled all-or-nothing
  from individual verse records that each independently pass that verifier.
- Tenant/brand binding, unique source IDs, and consistent book/chapter,
  translation/version, source name, rights basis/status, trust class, and
  source host across an aggregated range.

Missing verses, unpromoted or stale records, invalid attestations, duplicate
source IDs, mixed provenance, cross-chapter requests, and ranges over 50 verses
do not produce aggregated Scripture evidence. The workflow retains each
verse's individual reference and provenance; it does not create a synthetic
promoted passage record. This retrieval feature does not change review or
promotion authority.

## Retained dataset checksums

The prepared package manifest and validation report record the source archive
SHA-256 as:

`0d26cb5c41cc53b928ff333b85635170c760beb14030ad7955ffb1d534a62d71`

The derived `web_classic_66_verses.jsonl` is 20,752,372 bytes and its SHA-256
was independently recomputed from the retained dataset as:

`12d6c06e67b98d93cc84544f38fef589c980584ed8a5ffc7782ad965f224614c`

The original ZIP is not currently retained in the accessible Library, so a
fresh ZIP re-hash was not performed during this acceptance pass. Compare any
newly obtained copy with the manifest digest before reprocessing. The archive
manifest identifies the WEB 2020 stable text edition and reports HTML
generation on 24 November 2026; these are distinct pieces of metadata.

## Production database snapshot — 2026-12-05

The separate, previously authorized production import contains 31,098
populated verse candidate rows for workspace
`ws-e6eb6528d5b9` / brand `brand-f762c6f893b1`. Each row has a distinct
stable source ID and source chapter locator. The provenance repair attached
the archive digest, derived dataset digest, dataset filename/size, archive URL,
and source HTML generation date to all 31,098 rows.

All 31,098 rows remain unverified; rights review is still
`not_reviewed`, trusted source capture is `not_captured`, evidence review is
`not_submitted`, and zero rows are promoted. The local preparation
`manifest.json` and initial validation report preserve their original
pre-import snapshot; their statement that no KDO import had yet occurred is
historical and is superseded by the production-state record in
`docs/new-nature-scripture-passage-evidence.md`.

This adapter is not an import instruction or an authority to approve, promote,
or publish the candidate rows. Full teaching from these 31,098 rows remains
blocked until the existing governed source-capture, evidence-review, and
promotion process is completed. This work does not enable disabled gates,
change the evidence-review mode, alter brand/publishing settings, deploy
services, or publish a test post.
