# KDO AI Provider Port and Authority Boundary

## Principle

**AI is intelligence, not authority.** AI providers return interpretation evidence. They never create or execute KDO `ActionIntent` objects directly.

## Canonical flow

```text
OBSERVE
  ↓
AI Provider Port
  ↓
NVIDIA NIM / Cloudflare Workers AI / legacy adapters
  ↓
AIReceipt
  ↓
KDO Intelligence / Interpretation
  ↓
ActionIntent (created by KDO)
  ↓
Governance / Authorization
  ↓
Action Kernel
  ↓
ProviderReceipt
  ↓
Canonical Outcome
  ↓
Verification / Reconciliation
```

## Contracts

`AIReceipt` is evidence that an AI provider produced an interpretation. It is not an external side-effect receipt.

A successful `AIReceipt` must contain non-empty `raw_output`, provider/model provenance, a correlation ID, and a request fingerprint. Empty successful output is contract-invalid.

`ProviderReceipt` remains the contract for external side effects. The two receipts are intentionally separate.

## Provider symmetry

NVIDIA NIM is the primary provider behind the AI Provider Port. Nemotron 3.5 Super VL 120B A12B is the default model for general reasoning and interpretation; Poolside Laguna XS 2.1 is preferred for software-engineering callers. Both use the NVIDIA hosted OpenAI-compatible endpoint and the same server-side credential. Cloudflare Workers AI is the configured fallback. The default policy does not route these workloads through OpenRouter or Gemini. KDO policy selects an ordered provider/model chain for each task; application code does not depend on a vendor-specific model API.

The Cloudflare fallback adapter uses the OpenAI-compatible Workers AI endpoint at `/accounts/{account_id}/ai/v1/chat/completions` with API-token authentication. NVIDIA NIM uses the hosted endpoint configured by NVIDIA_NIM_BASE_URL. Both adapters are selected through KDO policy and can be changed without changing the KDO core.

## Authority rule

The adapter has no Action Kernel dependency and exposes no execution method. `services.ai_interpretation` is the KDO-owned translation boundary that can formulate an `ActionIntent` only from a successful AI receipt and a KDO-owned allowlist/policy.

An AI recommendation that is not in the KDO-permitted action set is rejected. The provider cannot expand the action surface.

## Failure semantics

- provider 4xx / invalid output → `failed`
- provider transport/5xx uncertainty → `uncertain`
- uncertain AI results are not treated as successful intelligence
- no AI result directly authorizes an external side effect
- provider outages can be handled by KDO routing policy or deterministic paths

## Render certification

`scripts/render_full_system_certification.py --live --exercise` can optionally invoke `/api/v1/ai/interpret` when `KDO_RUN_LIVE_AI=1`.

The live AI certification requires:

1. a real Render base URL and bearer token;
2. the configured provider credentials (the current certification script exercises the Cloudflare path; NVIDIA NIM requires its own live smoke test);
3. a successful `AIReceipt` with non-empty output;
4. explicit proof that `action_intent_created` is false at the provider boundary.

This proves provider invocation and authority separation. It does not, by itself, certify every AI provider or every sector workflow.

## Runtime consumer integration

The AI Provider Fabric is the preferred inference path for the existing LLM Gateway when NVIDIA NIM or Cloudflare credentials are configured.

Consumer services do not call NVIDIA or Cloudflare directly:

```text
Content Engine / Content Intelligence / AI Chat
                    ↓
               LLM Gateway
                    ↓
             KDO AI Policy
                    ↓
            AI Provider Port
                    ↓
        NVIDIA NIM (primary)
                    ↓ on failure
        Cloudflare Workers AI (fallback)
                    ↓
                AIReceipt
                    ↓
             Consumer result
```

The gateway preserves the authoritative `AIReceipt` on the runtime intelligence result. Structured generation additionally parses and validates the provider output before application use.

NVIDIA NIM is the primary policy route, with Cloudflare Workers AI as the configured fallback. The default workload policy no longer selects OpenRouter or Gemini. Legacy adapters remain registered for explicit legacy callers, but are not part of the default route. Removing or changing provider credentials changes availability/routing; it does not change Content Engine, AI Chat, Content Intelligence, Governance, or the Action Kernel contracts.


## NVIDIA NIM provider

The native nvidia_nim adapter uses NVIDIA_NIM_API_KEY and defaults to
https://integrate.api.nvidia.com/v1. Configure the key as a Render backend
secret; never expose it to the browser or commit it to source control.

Supported model IDs:

- poolside/laguna-xs-2.1 — preferred for routine classification,
  email triage, structured responses, ordinary chat, and routine engineering.
- nvidia/nemotron-3.5-super-vl-120b-a12b — reserved for Director synthesis,
  strategic analysis, complex reasoning, substantial generation, and complex
  engineering tasks.

The AI Brain chooses the model by workload rather than sending every call
to the largest reasoning model:

- Routine classification, email triage, short structured responses, and
  ordinary chat prefer NVIDIA Laguna XS 2.1.
- Director synthesis, strategic analysis, complex reasoning, and substantial
  document generation prefer NVIDIA Nemotron 3.5 Super VL 120B A12B.
- Routine software-engineering work prefers Laguna; a large engineering
  prompt paired with a substantial output budget may be promoted to the
  complex-engineering route, which tries Nemotron first.
- Cloudflare Workers AI remains the cross-provider fallback. It is not a
  second premium reasoning pass.

Workload selection is deterministic: explicit caller intent takes priority,
then bounded prompt-size/output-budget signals classify otherwise-unlabelled
work. Email triage remains on the routine route even for a long email. The
selector does not make a second LLM call to decide which LLM to use.

The provider adapter creates only an AIReceipt; KDO validation,
authorization, and Action Kernel boundaries remain unchanged.

Relevant optional environment settings:

- KDO_AI_NVIDIA_NIM_ENABLED (default 1)
- NVIDIA_NIM_BASE_URL (default https://integrate.api.nvidia.com/v1)
- NVIDIA_NIM_TIMEOUT (default 90 seconds)
