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

## Important retrieval compatibility boundary

This first adapter emits **one candidate per populated single verse**, for
example `John 3:1`. That is valid for the existing intake schema and its
explicit-reference validation. It does not by itself produce a candidate for a
multi-verse passage such as `John 3:1-8`.

The current promoted-passage retrieval helper compares the requested reference
to the stored `scripture_reference` by normalized exact equality. Therefore,
a collection of separate verse candidates does not automatically satisfy a
range request. This adapter does not change that retrieval behavior or add
range aggregation.

**Do not treat this adapter as a signal to bulk-import the corpus for general
Bible teaching yet.** Before any database import is considered, KDO needs a
separate, tested design for either preparing explicitly bounded passage-range
records or assembling a requested range from individually verified verse
records in the retrieval layer. Any such range must still pass the existing
trusted source capture, rights review, evidence review, and promotion
requirements. No governance gate should be bypassed to solve this limitation.
