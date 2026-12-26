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
tests/test_notion_knowledge_provider.py            # 67 focused tests, no network
core/redaction.py                                  # + Notion token prefixes
docs/NOTION_KNOWLEDGE_PROVIDER.md                  # this file
ENV.md                                             # configuration reference
.github/workflows/notion-knowledge-tests.yml       # focused CI job
```

Key behaviours:

- `build_notion_knowledge_provider_from_environment(...)` returns `None` unless
  the flag is truthy, so no credential read, no binding parse and no HTTP client
  exist in a default deployment.
- `NotionKnowledgeProvider.retrieve(workspace_id=..., query=...)` resolves the
  workspace binding first, then the credential, then performs one bounded
  `POST /v1/search`, verifies each candidate's ancestry against the binding, and
  reads at most `max_results` page bodies for excerpts.
- `compose_native_first_context(native_results=..., provider=...)` always returns
  the untouched native results first; external snippets can only be appended; any
  provider exception (including a timeout or a programming error) yields
  native-only with `external_reason=external_retrieval_failed` and
  `degraded=True`.
- `verify_sources(...)` re-checks previously cited pages for change, trash,
  revocation or staleness.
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

### 4.3 Notion authorization failure semantics

| Situation | Notion response | Provider result |
| --- | --- | --- |
| token revoked, expired, or workspace policy removed API access | `401 unauthorized` | `unauthorized`; the remaining candidates are withheld |
| capability or resource restriction | `403 restricted_resource` | `unavailable` |
| page deleted **or** never shared with the connection | `404 object_not_found` | excluded from evidence; `verify_sources` reports `inaccessible` |
| too many requests | `429 rate_limited` + `Retry-After` | `unavailable` (no retry in this phase) |
| Notion outage / overload | `5xx`, `529` | `unavailable` |
| redirect | `3xx` | refused, never followed (the bearer token must not travel) |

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
  (`outside_workspace_scope`, `source_trashed`, `ancestry_verification_budget_exhausted`, ...).
- Audit entries (`ExternalRetrievalAuditEntry`) are append-only records of
  workspace, outcome, reason, snippet ids and a **query fingerprint** — never the
  raw query text and never a credential. A sink failure cannot break retrieval.
  This phase ships `ListAuditSink`; production should point at the existing audit
  surface in a follow-up so entries are durable.

## 8. Verification performed

```
python -m pytest -q tests/test_notion_knowledge_provider.py
# 67 passed

python -m pytest -q tests/test_notion_knowledge_provider.py tests/test_telemetry_sanitize.py
# 83 passed
```

No test performs network I/O (`httpx.MockTransport`) and no real credential is
used.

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
   ancestor level, bounded by a per-retrieval request budget
   (`ancestry_verification_budget_exhausted` is a refusal, not a silent pass).
   Deep hierarchies will surface as exclusions; a cached ancestry map would help.
5. **Notion 404 is ambiguous.** A deleted page and a page that was never shared
   are reported identically, so `verify_sources` says `inaccessible` instead of
   guessing. Deletion is therefore detected, not distinguished.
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
