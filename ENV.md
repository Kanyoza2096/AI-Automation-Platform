# Kanyoza Systems Bot — Environment Variables

## Required

| Variable | Description | Example |
|---|---|---|
| `GEMINI_KEY` | Google Gemini API key | `AIza...` |
| `PAGE_ACCESS_TOKEN` | Facebook Page access token | `EAA...` |
| `PAGE_ID` | Facebook Page ID | `123456789` |
| `VERIFY_TOKEN` | Facebook webhook verify token | `my-secret-token` |
| `APP_SECRET` | Facebook app HMAC secret (webhook signature verification) | `abc123...` |
| `SESSION_SECRET` | Flask session signing secret | any random string |

## Recommended

| Variable | Description | Default |
|---|---|---|
| `GEMINI_MODEL` | Gemini model to use | `gemini-2.5-pro` |
| `OWNER_PSID` | Your Messenger PSID | — |
| `HF_TOKEN` | Hugging Face API token | — |
| `SUPABASE_URL` | Supabase project URL | — |
| `SUPABASE_ANON_KEY` | Supabase anon key | — |
| `SUPABASE_SERVICE_ROLE_KEY` | Supabase service role key | — |

## Code Guardian

| Variable | Description | Default |
|---|---|---|
| `GITHUB_USERNAME` | GitHub username | — |
| `GITHUB_TOKEN` | GitHub personal access token | — |
| `GUARDIAN_ENABLED` | Enable Code Guardian | `false` |
| `GUARDIAN_SCAN_HOURS` | Hours between scans | `24` |
| `GUARDIAN_EXCLUDE_REPOS` | Repos to skip (comma-separated) | — |

## Schedule

| Variable | Description | Default |
|---|---|---|
| `CONTENT_POSTING_HOURS_UTC` | Hours to post content | `4,7,10,14,17,19` |
| `NEWS_POSTING_HOURS_UTC` | Hours to post news | `6,13,18` |

## Server

| Variable | Description | Default |
|---|---|---|
| `PORT` | Server port | `5000` |
| `ENVIRONMENT` | Environment name | `production` |
| `LOG_LEVEL` | Logging level | `INFO` |

## Cloudflare Workers AI (image generation)

| Variable | Required | Notes |
|----------|----------|--------|
| `CLOUDFLARE_ACCOUNT_ID` | For CF images | Account ID from Cloudflare dashboard |
| `CLOUDFLARE_API_TOKEN` | For CF images | Token with Workers AI Run permission |

Free models used: FLUX.1-schnell, SDXL Lightning, SDXL base.
Also accepted via settings: `cloudflare_account_id`, `cloudflare_api_token`.

Without these, image path falls back to HuggingFace FLUX (needs `HF_TOKEN`) → Kroki → Picsum.


## Web Intelligence
TAVILY_API_KEY=
BRAVE_API_KEY=
NEWSAPI_KEY=


## Tool agent
Uses Gemini/orchestrator + Web Intelligence. No extra keys beyond LLM + optional Tavily/Brave.


## Chat tool agent (Messenger)
| Variable | Default | Notes |
|----------|---------|--------|
| `CHAT_TOOL_AGENT` | true | Route current-fact questions through tool agent |
| `CHAT_TOOL_AGENT_IN_GEMINI` | false | Also route inside gemini.generate_chat_response |

## Optional external knowledge: Notion (read-only, disabled by default)

Notion is an optional external knowledge provider. The KDO native Knowledge
Engine stays the retrieval authority. Nothing here is required for normal KDO
operation. See `docs/NOTION_KNOWLEDGE_PROVIDER.md` for the prerequisites,
activation checklist and threat model.

| Variable | Default | Notes |
|----------|---------|-------|
| `KDO_NOTION_KNOWLEDGE_ENABLED` | `false` | Master switch. Off means no credential read and no HTTP client. |
| `KDO_NOTION_INTEGRATION_TOKEN` | — | Notion integration secret. Deployment secret store only; never commit. |
| `KDO_NOTION_ALLOWED_WORKSPACES` | — | Comma-separated KDO workspace ids the single environment credential may serve. |
| `KDO_NOTION_WORKSPACE_BINDINGS` | — | JSON map of workspace id to `{"label", "allowed_root_page_ids", "allowed_data_source_ids"}`. Malformed values yield no bindings (fail closed). |
| `KDO_NOTION_API_VERSION` | `2026-12-01` | Sent as the required `Notion-Version` header. |
| `KDO_NOTION_BASE_URL` | `https://api.notion.com` | Any other host is rejected so the token cannot be sent elsewhere. |
| `KDO_NOTION_CONNECT_TIMEOUT_SECONDS` | `5` | 0.5–30 |
| `KDO_NOTION_READ_TIMEOUT_SECONDS` | `20` | 1–120 |
| `KDO_NOTION_MAX_SOURCE_AGE_SECONDS` | `2592000` | Sources older than this are reported `stale` during verification. |
| `KDO_NOTION_MAX_RESULTS` | `5` | 1–20 |
| `KDO_NOTION_INCLUDE_CONTENT` | `true` | Read page bodies for excerpts; `false` returns titles only. |
| `KDO_NOTION_SEARCH_OBJECT_TYPES` | `page` | `page`, `data_source`, or both. |
| `KDO_NOTION_MAX_VERIFICATION_REQUESTS` | `24` | Cap (2–200) on ancestor-walk and excerpt calls per retrieval **and** per `verify_sources` batch. Exhaustion excludes candidates / reports `unknown`; it is never an exception. |

Required Notion capability: **Read content** only.
