# KDO simplification — deletion ledger

Every removal in this mission is recorded here with the evidence that justified
it, the test that proves the supported path survived, and the reason anything was
*not* removed. Deletion without this record is not allowed.

Method for "unreferenced": the module is imported by nothing in the repository,
**including** dynamic resolution. Static import graphs miss
`importlib`/`__import__`/string registries, so every candidate is also searched by
dotted name and bare module name across code, docs, CI and SQL.

## Deleted

### `core/api_auth.py` (deleted)

| Evidence | Result |
| --- | --- |
| AST import graph, repo-wide | zero importers (no `import core.api_auth`, no `from core import api_auth`) |
| dotted-name and symbol search | zero code hits; only `settings.disable_event_api_auth` (unrelated flag) |
| self-description | module docstring: "DEPRECATED ADAPTER — Phase A elimination. Canonical authentication: core.species_auth.SpeciesAuth. Canonical tokens: core.api_tokens.APITokenManager." |
| canonical path live | `core/security/deps.py` and `middleware/request_context_middleware.py` call `core.species_auth.species_auth` directly |
| docs updated | removed the `core/api_auth.py` bullet from `docs/architecture/DIRECTOR_WORKLOAD_IDENTITY_AND_AGENT_REGISTRY_CONTRACT.md` |

Authentication coverage was mapped before deletion: the module was a thin adapter
that delegated *to* `SpeciesAuth` and held no validation or persistence logic of
its own, so removing it cannot weaken auth. `core/species_auth.py` and
`core/api_tokens.py` are untouched. This is the only auth surface removed, and no
route referenced it.

## Fixed instead of deleted

### `core/ssrf_guard.py` (wired in, plus a defect fix)

The guard was unreferenced, and it could not have been used as written:
`_is_private_ip()` returned `True` for any string that was not an IP literal, so
`validate_public_http_url("https://graph.facebook.com/...")` returned
`(False, "private_ip_literal")`. Every DNS host was rejected, which is why this
control was never wired.

Changes:

- `_is_private_ip` returns `False` for non-literal input; hostname resolution
  stays behind the `resolve_dns` flag.
- `SSRFBlockedError` and `guard_outbound_url()` added as the boundary API.
- `utils/http_client.py` (`HttpClient._request`, `AsyncHttpClient.request`)
  validates every outbound URL through the guard. Both clients gained
  `allow_private_hosts=False`; the escape hatch is explicit and unused today.
- Audited existing callers: every `HttpClient` base URL is public
  (`api.linkedin.com`, `kroto`/`kroki.io`, `picsum.photos`, Graph, Gemini). The
  only loopback destinations in the tree are the verifier's own supervisors, which
  use `httpx` directly and are unaffected.

Residual risk, documented rather than hidden: the synchronous client follows
redirects, so a public URL that redirects to a private address is not blocked by
the initial-URL check. `AsyncHttpClient` sets `follow_redirects=False` already.

Tests: `tests/test_outbound_url_guard.py` (20) — public hostname allowed
(regression for the defect), private/loopback/link-local/metadata literals and
`.internal`/`.local` hosts blocked, DNS-to-private blocked, and the boundary
refuses to hand a private URL to the session or the httpx client while still
sending public requests.

## Not deleted (blocked on evidence)

### `services/publish_worker.py`

Zero importers, but it is a publish-path component, it is referenced by
`.github/workflows/publish-worker-authorization-regression.yml` (`py_compile` plus
a filtered test), and it appears in `docs/architecture/CONVERGENCE_STATUS.md`.
Removing publish code without the capability map (Phase 3) would be an unreviewed
publishing change. Status: **REMOVAL BLOCKED**, revisit after the capability map.

### The versioned certification module set (144 files)

The earlier audit recorded "79 with no importer → DEPRECATE wholesale". An AST
import-graph pass over all 144 `services/{v*,c*,ipc*,phase9*,meta_agent*,enterprise_*}.py`
modules contradicts that classification:

| Bucket | Count | Meaning |
| --- | --- | --- |
| imported by runtime code | 75 | load-bearing (`api/`, `core/`, `domain/`, `models/`, `services/`) |
| imported only by `scripts/` | 0 | — |
| imported only by tests | 68 | certification evidence, exercised by its own test |
| no static importer | 1 | **still alive**: referenced by dotted name from a runtime registry |

Two concrete examples of why the wholesale deprecation was wrong:

- `services/phase9_reconciliation.py` is imported by `models/business_state_drift.py`
  and `services/business_state_drift.py`.
- `services/v67_recovery_lifecycle.py` is imported by `services/action_outbox_worker.py`
  — the worker that drains governed actions.

And the single "zero importer" module, `services/v70_8_customer_lifecycle_retention.py`,
is named as a string in the `modules` registry of
`services/v71_13_production_runtime_convergence.py`, whose `install_*_runtime` is called from
`main.py` during boot. A static graph reports it as dead; the platform would have
lost a boot-referenced module.

Status: **NO DELETION**. The correct disposition is per-module, after the
capability map, and only for modules that are neither imported nor named. Bulk
deletion of "certification" files is rejected on evidence.

## Characterised, not changed: `services/facebook.py`

I earlier described this module as legacy code "bypassing the governed connectors
path". Tracing it properly corrects that: `FacebookService` is the shared Graph /
Messenger **transport**, and the governed connector wraps it.

Importers (9): `services/connectors/connector_factory.py`,
`services/connectors/health_registry.py`, `dependency_registry.py`,
`core/circulation_path_probes.py`, `services/growth.py`,
`services/guardian_service.py`, `services/news_scraper.py`,
`services/v69_tenant_facebook_health_service.py`, plus `plugins/facebook/plugin.py`
through the service it builds.

`post_to_page` has exactly three live callers:

| Caller | Path | Governance |
| --- | --- | --- |
| `services/connectors/facebook_connector.py` | `create_connector()` → governed connector | inherits the connector contract |
| `plugins/facebook/plugin.py` | plugin operation, invoked through `retry_policy` | plugin boundary |
| `services/retry_policy.py` | retries the connector callback | none of its own |

So the risk is not "a duplicate facebook implementation". It is that **one
transport serves three invocation boundaries**, and only the connector path is
modelled by `services/connectors/`. A migration would have to move the plugin
operation and the retry wrapper onto the connector contract, which is a publishing
behaviour change and is therefore **not proposed here**. It needs a reviewed plan
with the publish-path tests (`tests/test_phase47_publish_path.py`,
`tests/pipeline/test_publish_end_to_end_contract.py`,
`tests/test_ipc*_connector_external_world_convergence.py`) as the acceptance
surface.

Evidence to keep in mind before any such plan: `services/facebook.py` also owns
`check_recent_duplicate`, `get_recent_posts`, health reporting and Messenger
send/typing/seen. It is not a thin publisher.

## Deletion procedure (for the next increment)

1. build the candidate list from the AST import graph;
2. subtract every module named by string anywhere (code, docs, CI, SQL);
3. subtract anything reachable from `main.py`, `Procfile`, `Dockerfile`, compose
   files or a workflow;
4. remove in dependency order (leaf first), one commit per module group;
5. after each removal, run the focused suite for that subsystem plus the
   import-graph check, and record the result here;
6. never batch a deletion with a behaviour change.
