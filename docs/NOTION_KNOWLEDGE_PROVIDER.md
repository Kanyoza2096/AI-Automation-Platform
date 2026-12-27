# Notion knowledge integration — Phase 1 (read-only, disabled by default)

Status: **implemented, disabled by default, not enabled in any environment.**
Scope: read-only provider + contracts + tests + this document. No route, no
migration, no Render/Supabase change, no Director execution or publish change.

## 1. What this is, and what it is not

Notion is an **optional external knowledge provider**. It is not a replacement
for the KDO native Knowledge Engine and it is not required for normal KDO
operation.

| Property | Value |
| --- | --- |
| Native KB role | operational knowledge and retrieval authority (unchanged) |
| Notion role | supplemental, attributable external evidence |
| Direction | read-only (no write-back, no page creation, no comments) |
| Default state | disabled (`KDO_NOTION_KNOWLEDGE_ENABLED` unset) |
| Authority granted | none (`grants_authority`, `publish_permitted` are structurally `False`) |
| Tenant model | one bound KDO workspace per retrieval, verified by page ancestry |
| Failure mode | degrade to native-only with a reason code |

Deliberately **not** in this phase: any FastAPI route, any Director engine
adapter registration, any durable binding store, any secret rotation automation,
any internet research, any Notion write.

The ChatGPT Notion connector is unrelated to this integration. It is an
authorization between ChatGPT and Notion and carries no credential that KDO can
or should use. KDO needs its **own** Notion connection (§4).

## 2. Existing architecture this builds on (evidence)

| Concern | Existing implementation | Decision |
| --- | --- | --- |
| Native KB storage | `migrations/004_knowledge_base.sql` `knowledge_entries` with `workspace_id` + `brand_id` | reused as the authority; untouched |
| Native retrieval | `services/knowledge_base.py:192` (`KnowledgeBase`), `:349` (`search`) | untouched |
| Tenant scoping | `repositories/knowledge_repository.py:71` `find_by_brand(brand_id, workspace_id)` refuses a missing workspace | pattern reused for the Notion binding |
| KB-first mission retrieval | `services/director/orchestration/knowledge_base_adapter.py:47` `BrandKnowledgeBaseMissionAdapter` (offline, no internet research) | untouched; Notion is a separate opt-in seam |
| Existing external-provider seam | `services/web_intelligence/base.py:36` `WebKnowledgeProvider` (search/fetch URL) | **not reused** (see below) |
| Contribution classification | `services/director/orchestration/contracts.py:78` `EngineContribution`, `:110` allows `side_effect_class="external_read_only"` | reserved for a future engine adapter |
| Workspace authority | `core/workspace_context.py` (token-bound workspace; `X-Workspace-ID` is never authoritative), `middleware/request_context_middleware.py` | untouched; the provider never trusts caller-supplied scope |
| Reserved workspace ids | `services/director/orchestration/workspace_authorization.py:31` | same reserved set is refused by a binding |
| Feature-flag + credential pattern | `services/kdo_engineering_openhands_cloud.py:180` `OpenHandsCloudSettings`, `:1213` `build_openhands_cloud_provider_from_environment` (returns `None` when off) | copied idiom |
| Redaction | `core/redaction.py::sanitize_error_message` (canonical) | extended with `ntn_`/`secret_` prefixes |
| Durable credential *reference* | `migrations/067_v69_3_5_integration_foundation.sql` `integration_credential_bindings(workspace_id, connection_id, credential_kind, secret_ref, ...)` — "Secret material is never stored here." | the intended home for a per-workspace Notion `secret_ref` (§4) |

### Why not reuse `WebKnowledgeProvider`

It is a good abstraction for its purpose, but not for this one:

- its contract is `search(query) -> WebResult[]` / `fetch(url) -> WebPage`
  against the public internet, which is exactly what the operator asked not to
  add;
- `WebResult`/`WebPage` carry no tenant identity, no binding, no edit time and no
  content hash, so attribution and freshness would have to be bolted on;
- it is synchronous `requests` with no redirect or tenant policy per provider;
- it has no notion of "authorized source", so a cross-tenant leak would be a
  one-line mistake rather than a structural refusal.

`services/knowledge_providers/contracts.py` defines the smaller, stricter
contract that Notion (and any future document provider) needs. No second
provider *framework* was created: contracts are ~3 dataclasses plus one composer.

## 3. What was implemented

```
services/knowledge_providers/
├── __init__.py     # package doc: native KB remains the authority
├── contracts.py    # provider-agnostic evidence, audit, native-first composition
└── notion.py       # read-only Notion settings/client/provider/readiness/verify
tests/test_notion_knowledge_provider.py            # 90 focused tests, no network
core/redaction.py                                  # + Notion token prefixes
docs/NOTION_KNOWLEDGE_PROVIDER.md                  # this file
ENV.md                                             # configuration reference
.github/workflows/notion-knowledge-tests.yml       # CI: provider + native KB regression
```

Key behaviours:

- `build_notion_knowledge_provider_from_environment(...)` returns `None` unless
  the flag is truthy, so no credential read, no binding parse and no HTTP client
  exist in a default deployment.
- `NotionKnowledgeProvider.retrieve(workspace_id=..., query=...)` resolves the
  workspace binding first, then the credential, then performs one bounded
  `POST /v1/search`, verifies each candidate's ancestry against the binding, and
  reads at most `max_results` page bodies for excerpts. No failure is converted
  into empty content (see §4.3): a candidate whose content cannot be read is
  excluded with a reason code, and a credential, rate-limit, outage, timeout or
  integrity failure withholds every snippet.
- `compose_native_first_context(native_results=..., provider=...)` always returns
  the untouched native results first; external snippets can only be appended; any
  provider exception (including a timeout or a programming error) yields
  native-only with `external_reason=external_retrieval_failed` and
  `degraded=True`.
- `verify_sources(...)` re-checks previously cited pages for change, trash,
  revocation or staleness. Because `retrieve()` emits **descendant** page ids,
  scope is not decided by id membership: each cited page is read once (metadata
  only, never content) and its ancestry is re-proven under a bound root with the
  same bounded budget. Binding roots are direct scope and cost no extra request.
- `render_external_evidence_block(...)` produces a bounded prompt block that
  states, in the block itself, that it is evidence and not instruction.

## 4. Minimum prerequisites for a secure Notion API integration

Nothing below is enabled by this change; this is the honest checklist.

### 4.1 Notion side

1. An internal Notion connection (or a personal access token for evaluation) with
   **Read content only** — the capability set is chosen at creation and is the
   least privilege that can read pages
   (`developers.notion.com/reference/capabilities`).
2. The connection is **shared explicitly** with the specific root page(s) or
   database(s) that belong to the tenant. A connection can only see content that
   was shared with it, and it inherits children of a shared page.
3. One connection per tenant boundary is strongly preferred. If a single
   connection spans tenants, the binding in §4.2 is the only thing preventing a
   cross-tenant read, so it must be created and reviewed by an operator.
4. A known API version is pinned with the required `Notion-Version` header
   (`developers.notion.com/reference/versioning`); this provider defaults to
   `2026-12-01`.

### 4.2 KDO side

1. **A durable per-workspace binding** of the allowed Notion roots. Today this is
   `KDO_NOTION_WORKSPACE_BINDINGS` (JSON in the deployment environment) because
   adding a table would require a production migration, which is out of scope for
   this phase. Production should move it to a durable, operator-approved record.
2. **A durable per-workspace credential reference.** The designed surface already
   exists: `integration_credential_bindings` stores `workspace_id`,
   `credential_kind` and a `secret_ref` — never the secret. The actual secret
   stays in the deployment secret store. The provider already consumes exactly
   this shape through `NotionCredentialResolver.resolve(workspace_id)`; a
   `SupabaseNotionCredentialResolver` reading `secret_ref` is the follow-up work,
   and it needs no change to `notion.py`.
3. **How KDO obtains the token without exposing it.** Two acceptable paths:
   - *operator-supplied (recommended for phase 1)*: a workspace operator creates
     the Notion connection and pastes the token into the deployment secret store
     (Render environment variable / secret file), never into the database, a
     ticket, a chat message or the repository. KDO stores only the `secret_ref`.
   - *tenant OAuth (later phase)*: a Notion public connection with the
     authorization-code flow, so each tenant authorizes its own workspace. That
     requires a callback route, state signing, token storage and rotation — a
     dedicated, separately reviewed increment.
4. **An operator-approved activation step.** Enabling the flag is a deployment
   change (§6), not a code path a model can reach.

### 4.3 Failure semantics — decided per phase, never silently degraded

The provider never converts a failure into empty content. What a failure means
depends on *which* call failed, because the two calls answer different
questions.

| Situation | Notion response | During search, ancestor walk or readiness | During content (`blocks/.../children`) |
| --- | --- | --- | --- |
| token revoked / expired / workspace policy | `401 unauthorized` | whole retrieval `unauthorized`, **all snippets withheld** | whole retrieval `unauthorized`, **all snippets withheld** (including already-read ones) |
| capability or per-resource restriction | `403 restricted_resource` | candidate **excluded** (`outside_workspace_scope`): that ancestor's ownership is unproven | whole retrieval `unavailable` (`notion_restricted`), **all snippets withheld** — a page already proven to be in scope being refused is a capability regression, not a scope question |
| page deleted, or never shared | `404 object_not_found` | candidate excluded | candidate **excluded** (`source_inaccessible`), no title-only fallback |
| malformed / conflicting read | `400`, `409` | candidate excluded | candidate **excluded** (`source_content_unavailable`) |
| too many requests | `429 rate_limited` | `unavailable` (no retry in this phase) | whole retrieval `unavailable` |
| outage / overload | `5xx`, `529` | `unavailable` | whole retrieval `unavailable` |
| timeout / transport error | — | `unavailable` | whole retrieval `unavailable` |
| response integrity (invalid JSON, oversized) | `2xx` with bad body | `unavailable` | whole retrieval `unavailable` |
| redirect | `3xx` | refused, never followed | refused, never followed |

Two consequences worth stating plainly:

- A retrieval that has already read authorized snippets **discards them** when a
  later call fails with 401/403/429/5xx. After a credential or provider failure,
  the scope of the earlier candidates is no longer being proven either.
- A `404`/`400` on one page never fabricates evidence for it. The candidate is
  excluded with a reason code, so a title alone can never masquerade as a
  verified excerpt. Titles are only returned without body text when
  `KDO_NOTION_INCLUDE_CONTENT=false`, which is an explicit operator choice.

### 4.3.1 What `verify_sources` reports

Verification answers one question: may this previously cited source still be
used? It reads page **metadata** (`GET /v1/pages/{id}`) plus the bounded parent
walk. It never reads page content.

| Situation | Reported status |
| --- | --- |
| root of the binding, or descendant proven under a bound root, unchanged | `present` |
| `last_edited_time` differs from what was cited | `changed` |
| older than `KDO_NOTION_MAX_SOURCE_AGE_SECONDS` | `stale` |
| `in_trash` is true | `trashed` |
| `404` on the page (deleted, or never shared) | `inaccessible` |
| `403` on the page | `restricted` |
| ancestry walk reaches an unbound parent, `workspace` parent, or exceeds depth | `out_of_scope` |
| `401` anywhere | `revoked` for that source **and every remaining source**, no further requests |
| budget spent before the source could be proven | `unknown` + `verification_budget_exhausted` |
| other provider failure (429/5xx/timeout/transport/integrity) | `unknown` + the client's reason code |

`out_of_scope` is also what an *unproven* source gets (for example
`ancestry_depth_exceeded`): unproven is never reused as evidence.

### 4.4 Request budget

One retrieval may spend at most `KDO_NOTION_MAX_VERIFICATION_REQUESTS` (default
24, bounds 2–200) Notion calls on ancestor walks and excerpt reads. Spending it
is **not** an exception and **not** a failure: the remaining candidates are
excluded (`excerpt_budget_exhausted` / `ancestry_verification_budget_exhausted`)
or the retrieval returns the already-authorized snippets with
`notion_request_budget_exhausted`. `retrieve()` has no path that raises
`_BudgetExhausted` to its caller.

## 5. Threat model and the control that answers it

| Threat | Control | Test |
| --- | --- | --- |
| Cross-tenant read through a shared token | every candidate must descend from a bound root; unbound or reserved workspace refused before credential resolution | `test_page_under_other_workspace_root_is_excluded`, `test_unbound_workspace_is_refused_before_credential_resolution` |
| Silent enablement | flag defaults off; builder returns `None`; disabled provider never resolves a credential or opens a socket | `test_builder_returns_none_when_flag_absent_or_false`, `test_disabled_provider_never_resolves_credential_or_opens_network` |
| Accidental write to Notion | explicit read-operation allowlist checked before send; no write method exists | `test_write_operation_is_refused_before_any_request_is_sent`, `test_provider_exposes_no_mutating_operations` |
| Secret leakage via logs/errors | token excluded from `repr`, replaced and redacted in provider detail, `redacted()` projection, canonical redactor extended | `test_token_never_appears_in_settings_projection_or_errors`, `test_provider_error_detail_is_redacted` |
| Credential exfiltration via a rewritten base URL | only `https` + `api.notion.com` (or a loopback test host) is accepted | `test_insecure_or_foreign_base_url_is_rejected` |
| External evidence treated as verified knowledge or as instructions | `external_unverified_evidence` label, `grants_authority=False`, evidence-only prompt block, native-first composer | `test_rendered_evidence_block_is_labelled_as_evidence_not_instruction` |
| External failure degrading native retrieval | native results are supplied by the caller and returned unchanged; every failure path is native-only | `test_native_results_are_preserved_when_provider_fails` |
| A content-fetch failure degrading into title-only "evidence" | `_excerpt` never catches a provider failure; 401/403/429/5xx/timeouts/integrity fail the whole retrieval, 404/400/409 exclude the candidate — no error path emits a snippet | `test_content_fetch_failure_withholds_every_snippet`, `test_token_revoked_between_search_and_block_fetch_stops_retrieval`, `test_inaccessible_page_content_is_excluded_not_title_only` |
| Budget exhaustion escaping as an exception | both spend sites convert to an exclusion and `retrieve()` has a defence-in-depth clause for any future site | `test_excerpt_budget_exhaustion_becomes_an_exclusion`, `test_budget_exhaustion_never_escapes_retrieve` |
| Descendant citations never revalidated (id-membership-only scope check) | `verify_sources` re-proves ancestry under a bound root before returning any status | `test_verification_of_descendant_source_present`, `..._changed`, `..._trashed`, `..._inaccessible`, `test_verification_of_descendant_outside_another_root_is_out_of_scope` |
| Audit loss hidden | sink failures counted (`audit_status()`, `readiness.audit_failures`), never claimed durable | `test_audit_status_counts_sink_failures_and_surfaces_them` |
| Stale or deleted citations persisting | `verify_sources` reports `changed`/`trashed`/`inaccessible`/`revoked`/`stale` | `test_verification_reports_inaccessible_when_page_is_gone`, `test_changed_source_is_detected_by_edit_time` |
| Prompt-injection text from a Notion page | bounded, control-character-stripped, labelled as untrusted data — contained, **not** neutralized | `test_sanitize_external_text_strips_control_characters` |

## 6. Configuration reference (placeholders only)

All values are placeholders. No real token belongs in a repository file.

```bash
# Off by default. Set to "true" only as an approved deployment change.
KDO_NOTION_KNOWLEDGE_ENABLED=false

# Notion integration secret. Store it in the deployment secret store only.
# Never commit, print, or paste it into a ticket or chat.
KDO_NOTION_INTEGRATION_TOKEN=<notion-integration-token>

# Which KDO workspaces the single environment credential may serve.
KDO_NOTION_ALLOWED_WORKSPACES=<workspace-id>

# Per-workspace scope. Keys are KDO workspace ids; ids are Notion page ids.
KDO_NOTION_WORKSPACE_BINDINGS={"<workspace-id>":{"label":"<label>","allowed_root_page_ids":["<root-page-id>"],"allowed_data_source_ids":["<data-source-id>"]}}

# Optional tuning (defaults shown).
KDO_NOTION_API_VERSION=2026-12-01
KDO_NOTION_BASE_URL=https://api.notion.com
KDO_NOTION_CONNECT_TIMEOUT_SECONDS=5
KDO_NOTION_READ_TIMEOUT_SECONDS=20
KDO_NOTION_MAX_SOURCE_AGE_SECONDS=2592000
KDO_NOTION_MAX_RESULTS=5
KDO_NOTION_INCLUDE_CONTENT=true
KDO_NOTION_SEARCH_OBJECT_TYPES=page
KDO_NOTION_MAX_VERIFICATION_REQUESTS=24
```

A malformed `KDO_NOTION_WORKSPACE_BINDINGS` payload yields **no** bindings at all
(`notion_bindings_not_json` / `notion_binding_entry_invalid`) rather than a
partially trusted set.

### Activation checklist

1. Create the Notion connection with **Read content** only; share it with the
   tenant's root page.
2. Put the token in the deployment secret store; record only its reference.
3. Set the binding JSON for exactly that workspace and root.
4. Keep `KDO_NOTION_KNOWLEDGE_ENABLED=false` until `probe_readiness(workspace)`
   returns `ok` in a staging run and the binding has been reviewed.
5. Confirm native-only behaviour is unaffected with the flag off
   (`tests/test_notion_knowledge_provider.py` covers this).

### Rollback

Set `KDO_NOTION_KNOWLEDGE_ENABLED=false` and redeploy. No state, no schema and no
native KB data is involved; the provider is constructed only when the flag is on.

## 7. Observability

- `NotionKnowledgeProvider.readiness()` — configuration only, no network.
- `NotionKnowledgeProvider.probe_readiness(workspace_id)` — non-mutating
  `GET /v1/users/me`; distinguishes `disabled`, `not_bound`, `not_configured`,
  `unauthorized`, `unavailable`, `ok`.
- `retrieve(...)` returns a status + stable reason code, never an exception, plus
  `exclusions` explaining each refused candidate
  (`outside_workspace_scope`, `source_trashed`, `source_inaccessible`,
  `source_content_unavailable`, `excerpt_budget_exhausted`,
  `ancestry_verification_budget_exhausted`, ...).
- Whole-retrieval failures use the client's reason codes directly
  (`notion_authentication_failed`, `notion_restricted`, `notion_rate_limited`,
  `notion_provider_unavailable`, `notion_timeout`, `notion_transport_error`) so
  an operator can alert on revocation and outage separately. Never-retried
  statuses are reported, not hidden.
- Audit entries (`ExternalRetrievalAuditEntry`) record workspace, outcome,
  reason, snippet ids and a **query fingerprint** — never the raw query text and
  never a credential.
- Auditing is **best effort, not a durability guarantee**. A sink that raises
  cannot break retrieval, so the failure is swallowed and counted instead of
  raised: `audit_status()` returns `{sink, attempts, recorded, failed, durable:
  false, best_effort: true}` and `probe_readiness(...)` exposes the cumulative
  `audit_failures`. An operator can therefore alert on `failed > 0`, but a lost
  entry is gone. This phase ships in-memory `ListAuditSink`; a durable sink
  (existing platform audit surface) is a follow-up, and until it exists no claim
  of a complete audit trail should be made.

## 8. Verification performed

```
python -m pytest -q tests/test_notion_knowledge_provider.py
# 90 passed

python -m pytest -q tests/test_notion_knowledge_provider.py tests/test_telemetry_sanitize.py \
  tests/test_knowledge_base_retrieval.py tests/test_knowledge_repository_workspace_scope.py \
  tests/test_knowledge_repository_fail_closed.py tests/test_lightweight_knowledge_checks.py \
  tests/test_director_brand_knowledge_base_adapter.py tests/test_director_brand_knowledge_retrieval_boundary.py
# 140 passed
```

No test performs network I/O (`httpx.MockTransport`) and no real credential is
used.

The CI job `.github/workflows/notion-knowledge-tests.yml` runs **exactly the
combined command above** (140 tests) with a focused dependency set
(`pytest`, `pytest-asyncio`, `httpx`, `pydantic`, `pyyaml`, `fastapi`,
`cryptography`). That dependency set was verified by running the same command in
a clean virtualenv containing only those packages. CI does not run the whole
repository suite; other suites have their own workflows.

### API version verification

`2026-12-01` was re-checked against the official documentation on 2026-12-26:

- `https://developers.notion.com/reference/versioning.md` — every request example
  sends `Notion-Version: 2026-12-01`, and the upgrade-guide list tops out at
  `2026-12-01` (then `2026-03-11`, `2025-09-03`).
- `https://developers.notion.com/page/changelog.md` — newest entries are December
  2026; no newer API version is announced.
- `https://developers.notion.com/llms-full.txt` — `Notion-Version: 2026-12-01`
  appears in the search, retrieve-page and block-children examples this provider
  uses.

The value is pinned in `DEFAULT_API_VERSION` and asserted by
`test_api_version_default_matches_pinned_documented_version`, so a change is a
deliberate, reviewed edit rather than a drift.

## 9. Residual risks and open items

1. **No API route.** The provider has no HTTP surface yet. Wiring one requires a
   workspace-bound human identity, a flag-gated router and route-level tests;
   that is a separate increment and is intentionally absent here.
2. **Single-token bridge.** `EnvironmentNotionCredentialResolver` hands one token
   to an allowlisted set of workspaces. It is safe only while every allowlisted
   workspace is inside the same Notion tenant. Multi-tenant deployments must use
   the durable resolver (§4.2).
3. **Bindings are environment JSON.** Not durable, not auditable beyond the
   deployment history, and not editable per tenant without a redeploy. A durable,
   operator-approved binding record is required before scale.
4. **Ancestry cost.** Verifying a page's root costs one `GET /v1/pages/{id}` per
   ancestor level, bounded by `KDO_NOTION_MAX_VERIFICATION_REQUESTS`
   (`ancestry_verification_budget_exhausted` / `excerpt_budget_exhausted` are
   refusals, not silent passes). Deep hierarchies surface as exclusions; a cached
   ancestry map would help.
5. **Notion 404 is ambiguous.** A deleted page and a page that was never shared
   are reported identically, so `verify_sources` says `inaccessible` instead of
   guessing. Deletion is therefore detected, not distinguished.
5b. **Verification reads one page the caller names.** Proving that a cited page
   is a descendant requires reading that page's metadata before its parents can
   be walked. With the single-token environment bridge this makes an arbitrary
   cited id a *limited* existence oracle across tenants (a page in another
   tenant's Notion answers `out_of_scope`, never with content). A per-workspace
   durable credential removes the cross-tenant case entirely; that is the same
   follow-up as §4.2.
6. **No retry.** `429`/`5xx` fail closed rather than retrying; with the documented
   3 requests/second connection budget, a retry policy is a deliberate later
   decision.
7. **External text is untrusted, not sanitized for meaning.** A page can contain
   instructions aimed at a model. The provider bounds and labels it and the
   composer keeps native first, but nothing can prevent a model from being
   persuaded by well-crafted text. Treat any external-sourced recommendation that
   changes an action as needing the same approval it would need anyway.
8. **Staleness is advisory.** `KDO_NOTION_MAX_SOURCE_AGE_SECONDS` classifies
   sources as stale during verification; nothing yet acts on that automatically.
9. **No engagement/outcome feedback loop** from external evidence into
   calibration. Out of scope for phase 1.
10. **A 403 mid-content-read fails the whole retrieval.** That is deliberate (a
    page already proven to be in scope being refused is a capability
    regression), but it means one over-permissioned page cannot take down a
    query — a *revoked capability* can. The cost of a false positive here is a
    native-only answer with a loud reason code; the cost of the alternative is
    emitting unverified evidence.
