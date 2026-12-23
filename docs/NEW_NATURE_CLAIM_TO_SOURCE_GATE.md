# New Nature claim-to-source gate

Brand scope: New Nature in Christ Community (`brand-f762c6f893b1`,
workspace `ws-e6eb6528d5b9`). Other brands are unchanged.

## Diagnosis

Two published New Nature posts were independently unfaithful to their own
retrieved passages:

- Mark 10:33-40 (`pub_20261218_0ae844cc`) rendered "handed over" as "to us",
  attributed "first will be last" to `vv35-41`, and imported material from
  10:45/10:21 outside the selected passage.
- Galatians 2:9-16 (`pub_20261217_dc2ee771`) said Peter and James confronted
  Paul, although Paul confronts Peter/Cephas at Antioch, and included purported
  quotations absent from the cited passage.

Both posts carried `evidence_source_ids`, but published with
`semantic_review.status=advisory`, `approved=true`,
`supporting_source_ids=[]` and `evidence_validation.supporting_source_ids=[]`.
A later 1 Kings 16:17-24 job was correctly held because its caption cited
1 Kings 16:26. The citation validator therefore works for one reference shape
(fully qualified canonical `Book C:V`) but not for bare, abbreviated or
`vv N-M` shapes.

The primary defect is a **vacuous, disabled claim-to-source approval gate**.
`ValidateContentStep` hard-coded:

```python
evidence_result = {"ok": True, "status": "disabled", "supporting_source_ids": []}
```

and `PublishStep` required exactly `status == "disabled"` while accepting a
`semantic_review.status` of `advisory`. A model completion was effectively
being treated as approval. Free-form generation at temperature 0.75 is an
enabling condition, not the reason inaccurate content passed. Retrieval
contamination and duplicate generation were not evidenced.

## What the gate enforces

`services/new_nature_claim_verification.py` is a deterministic contract plus
an injected claim-inventory verifier. It is a **quality gate only**:
`verification_status` is `quality_gate_only` and `grants_publish_authority` is
always `False`. It never writes, promotes or attests a knowledge entry and is
not WP-04 evidence verification.

1. **Immutable source of truth.** `build_scripture_truth` reads the retrieved
   WEB verses and requires, per row, a non-empty `source_id`, non-empty verse
   text and a parseable per-verse `scripture_reference` in one book/chapter.
   Anything else fails closed (`no_retrieved_passage`).
2. **Exact quotation matching.** A quoted span of three or more words must
   appear verbatim (case/punctuation/whitespace normalised) in the retrieved
   passage, unless the surrounding sentence labels it a paraphrase. Quoted
   Scripture is never invented.
3. **Reference range checks.** Every citation must resolve to verses in the
   retrieved passage:
   - canonical full references (`Mark 10:33-40`, `1 Kings 16:17`);
   - common abbreviations and aliases (`Mk`, `Gal`, `1 Cor`, `Ps`);
   - bare chapter:verse when a book context exists (`10:45`, `11:5`);
   - `verse N` / `vv N-M` forms (`vv35-41`).
   Clock times (`7:00`, `9:30`, `8:00`, `5:00`, `11:30`) are not treated as
   citations. Ambiguous bare tokens outside the retrieved chapter are ignored
   unless the sentence explicitly cites Scripture.
4. **Claim inventory.** Every material `fact`/`quotation` claim reported by the
   verifier must have non-empty `source_ids` that resolve to the retrieved
   verses, a non-empty `evidence_span` that is an exact substring of the cited
   verses, and must be `supported`. `interpretation`/`application` claims are
   recorded separately and must not carry unsupported source bindings. Where a
   claim names two or more actors that the passage also names, the cited verses
   must contain all of them.
5. **Fail closed.** Missing verifier, verifier exception, malformed inventory,
   empty inventory, empty/unresolved source ids, ungrounded spans and
   out-of-range references all block. Nothing is approved on an advisory
   boolean.

## Where it is enforced

- `GenerateContentStep` re-runs the gate after every bounded repair, so a
  repair that introduces a new unsupported claim is rejected rather than
  accepted.
- `ValidateContentStep` makes the decision authoritative for New Nature and
  replaces the operator-disabled evidence block with the claim decision.
- `PublishStep` refuses to publish New Nature unless
  `claim_verification.status == "verified"` and, when material claims exist,
  `supporting_source_ids` is non-empty. Other brands keep the existing
  `status == "disabled"` contract.
- `POST /posts` manual New Nature generation runs the same gate before
  publishing is attempted.
- `dependency_registry.post_publish_workflow_factory` injects
  `NewNatureScriptureClaimVerifier`, which supplies a governed-gateway claim
  inventory. Its output is untrusted: the gate re-checks every id and span.

KB-only operation is preserved. No internet research, external retrieval,
evidence promotion or new trust requirement is added. User-supplied KB material
is used exactly as retrieved.

## Structured drafting assessment

Structured, passage-grounded drafting (emit facts/quotes with verse ids, then
render natural prose) is a reasonable New Nature-specific generation strategy,
and the claim inventory used here is a step toward it. It is not the fix by
itself: a structured generator that is free to assert unbound facts would still
need the same gate. Free-form generation is therefore left enabled and is not
disabled globally; temperature and prompt wording are untouched. A future
change may make the verifier consume a structured draft directly, but the
publish decision must continue to come from this gate.

## Remaining limits

- The deterministic layer cannot detect every paraphrase-level
  misattribution. A caption that asserts the wrong actor without quotation
  marks and without a cited verse that omits a named actor is caught only if
  the claim verifier reports it. The gate blocks any verifier-reported
  `unsupported`/`uncertain` claim, but a verifier that confidently mislabels a
  factual error as `interpretation` can still pass. This is the honest
  residual and is why the verifier is required rather than optional.
- Pronoun-carried actors ("he drew back") are not resolved; single-actor claims
  skip the multi-actor presence check.
- The verifier adds one governed-gateway call per verification (bounded by the
  repair limit). If the gateway is unavailable, New Nature publishing fails
  closed rather than publishing unverified.
- Clock-time detection is heuristic. It is tuned to the observed forms and
  prefers ignoring an ambiguous bare token over false-blocking a service time.

## Tests

`tests/test_new_nature_claim_verification.py` reproduces the Mark and
Galatians patterns without credentials: fabricated quotation, wrong actor,
out-of-range full/bare/abbreviated references, `vv` ranges, clock times, empty
and unresolved support ids, ungrounded spans, disabled checker, repair that
introduces a new claim, valid supported interpretation, and workflow/publish
enforcement. Broad post/content/pipeline suites show the same failures as
`staging` (`ac17e84`) with only the new tests added.
