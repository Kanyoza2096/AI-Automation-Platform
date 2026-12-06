# New Nature Scripture range retrieval

## Purpose

The WEB 66-book offline adapter emits a single non-authoritative candidate per populated verse. The previous retrieval path used a small TF-IDF result window and exact-reference matching, so independent verse records could not reliably satisfy a request such as `John 3:1-8`.

## Retrieval behavior

- Adds an exact Scripture-reference lookup over the already-loaded, tenant-scoped KnowledgeBase index. This avoids depending on vector ranking to return each requested verse.
- Keeps the existing exact whole-passage record path.
- For bounded same-chapter references of up to 50 verses, supports an all-or-nothing aggregation of individual verse entries.
- Every verse must independently pass the existing promoted Scripture verifier, including tenant binding, source type, verified status, content hashes, review identifiers, rights metadata, and signed source-snapshot attestation.
- All verses must have distinct source IDs and a consistent book/chapter, translation, edition, source name, rights basis/status, and source host.
- A missing verse, stale/forged/unpromoted record, mixed source/edition, duplicate source ID, cross-chapter request, or range larger than 50 verses produces no aggregated Scripture evidence.
- Aggregated context retains each verse's own reference and provenance. It does not create or persist a synthetic promoted passage record.

## Governance boundaries

This is retrieval-only code. It does not fetch Bible content, write to Supabase, create evidence reviews, sign source snapshots, approve/promote records, authorize publishing, apply migrations, deploy services, change brand settings, or activate pipeline gates. Existing review and promotion authority remains unchanged.

## Tests

Adds coverage for same-chapter expansion and rejection boundaries, complete versus incomplete range assembly, mixed edition rejection, tenant-scoped exact reference lookup, and KnowledgeContextStep retrieval of a complete range from per-verse records.
