# 0.49 - connector drift: vendor APIs that moved underneath us

048 fixed five connectors with a "doesn't work" label and ended on a warning:
the five were the worst of a class, every connector pins a vendor URL and API
version, and nothing tracks whether those are still current. This round works
through that class. A read-only triage against vendor documentation listed
three connectors as broken, nine as at risk, and fourteen as unverified. Each
item was re-checked against the vendor's current documentation (as of
2026-12-06) before anything was changed; where the triage was wrong, that is
recorded below.

Method, unchanged from 048: every fix is pinned by a request-shape test that
runs the connector in real Node with `globalThis.fetch` replaced by a
recorder, and asserts the exact URL, method, headers and body. The tests are
in `tests/test_connectors_049.py`. Its `call()` helper is 048's
`call_connector()` plus multipart (`FormData`) capture. `mcp-bridge` is the
exception: it is a protocol client with streams, sessions and retries, so it
runs against a real local HTTP server that plays a modern or legacy MCP
server. **Nothing in this round was exercised against a live vendor API.**

## Verdicts

| Connector | Triage | Verified against docs | Done |
|---|---|---|---|
| `mcp-bridge` | broken | Not a conformant Streamable HTTP client, for either the current or the previous revision | Rewritten as a dual-era client |
| `langfuse` | broken | Confirmed: Cloud removed the write and read paths on 2026-11-16. The triage's suggested `/ingestion` batch replacement was removed too | Writes moved to OTLP, reads to v2 observations |
| `elevenlabs` | broken | Confirmed, plus two more bugs: `output_format` in the body, STT field `audio` | Fixed |
| `firecrawl` | at risk | Worse than stated: v1 **stops working 2026-12-10** and returns 410 | Moved to v2 |
| `shopify` | at risk | Confirmed. A retired version silently "falls forward" | Pinned 2026-10; products moved to GraphQL in the follow-up round |
| `whatsapp` | at risk | Confirmed: v18.0 expired 2026-01-26 | Moved to v26.0 |
| `pinecone` | at risk | Confirmed: version out of window. No shape changes | Moved to 2026-07 |
| `zendesk` | at risk | Confirmed: no new tokens since 2026-10-27, all disabled 2027-04-30 | OAuth paths added, token path kept |
| `supabase` | at risk | Confirmed | Bearer sent only for JWT keys |
| `hubspot` | at risk | Dated paths confirmed. The "Sept 2027" date was **not** found in any HubSpot source | Moved to `/crm/objects/2026-09` |
| `exa` | at risk | Confirmed: `/findSimilar` deprecated and still served | Reimplemented on `/contents` + `/search` |
| `tavily` | at risk | Bearer is the only documented auth. Body `api_key` removal is not stated anywhere | Moved to Bearer |
| `aws-s3` | unverified | **Real bug**: the list parser dropped every other object. SigV4 encoding was also wrong | Fixed |
| `gdrive` | unverified | **Real bug**: Sheets were exported as `text/plain`, which is unsupported. Shared drives were invisible | Fixed |
| `sendgrid` | unverified | `GET /marketing/contacts` is a 50-contact sample, and email search is case-sensitive | Fixed within the API's 50-contact cap |
| `cloudflare-workers` | unverified | KV keys were not percent-encoded | Fixed |
| `qdrant` | unverified | `points/search` is deprecated | Moved to the Query API |
| `sap` | unverified | `APIKey` is the sandbox convention only. Real tenants use a communication user | Basic auth and CSRF added (moderate confidence) |
| `servicenow` | unverified | `sysparm_query` was not URL-encoded. `created_on` is not a field | Fixed |
| `gcs` | unverified | OK. Cannot page past the first page | Pagination added in the follow-up round |
| `linear`, `resend`, `redis`, `google-sheets` | unverified | OK against current docs | No change |
| `websearch` | unverified | Uncertain: scrapes an undocumented DuckDuckGo HTML page through Jina Reader | Follow-up round: fails loudly, points at tavily/exa/firecrawl |
| `abra`, `helios` | unverified | Paths do not match the public APIs found (evidence below) | Rewritten in the follow-up round against ABRA Gen help and the Inuvio OpenAPI specs |

---

## mcp-bridge - the route to vendor MCP servers

**Was:** a JSON-RPC POST with `Accept: application/json` only. It could not
read SSE replies, dropped `Mcp-Session-Id`, never sent
`notifications/initialized`, and announced `protocolVersion: 2024-11-05`.
That is not a conformant client for either the current or the previous
revision, and most real servers rejected it.

**Spec now (revision 2026-07-28):** the protocol is stateless. It has no
`initialize` handshake, no protocol-level sessions, and no GET stream.

- Every request is a POST that carries `_meta` with
  `io.modelcontextprotocol/protocolVersion`, `clientInfo` and
  `clientCapabilities`.
- Selected fields are mirrored into headers: `MCP-Protocol-Version`,
  `Mcp-Method`, and `Mcp-Name` (for `tools/call`, `resources/read` and
  `prompts/get`). Values that are not header-safe use the
  `=?base64?...?=` sentinel.
- Tool parameters annotated `x-mcp-header` must be mirrored as
  `Mcp-Param-{Name}`. Tools with invalid annotations must be excluded from
  `tools/list`.
- Replies are JSON or a request-scoped SSE stream.
- Results carry `resultType`, which is absent on older servers. A value of
  `input_required` is a multi-round-trip request.
- Error codes -32020 (HeaderMismatch), -32021 and -32022
  (UnsupportedProtocolVersion, which lists `data.supported`) identify a
  modern server.

**Back-compat rule:** try a modern request first. A 4xx whose body is not a
recognised modern error means a legacy server: fall back to `initialize`.

**Done:** a dual-era client.

- **Modern:** stateless requests carrying all mirrored headers.
  - `call_tool` reads the tool's schema through `tools/list` before calling
    it, so `x-mcp-header` parameters can be mirrored.
  - A HeaderMismatch triggers one re-list and one retry.
  - `nextCursor` pagination is followed.
  - `input_required` fails with a message naming the requested input kinds.
    The bridge cannot answer elicitation or sampling.
- **Fallback:** on a non-modern 400, 404 or 405, or an
  UnsupportedProtocolVersion error that lists only legacy versions, the
  client switches to the legacy path:
  - It sends `initialize` (2025-11-25), then `notifications/initialized`.
  - It carries `MCP-Session-Id` and `MCP-Protocol-Version` on later
    requests.
  - It re-initializes once on a 404 for an expired session.
  - It declines server-initiated requests on SSE by answering -32601,
    instead of leaving the server waiting.
  - The CLI path ends the session with `DELETE`.
- **Unsupported:** the deprecated 2024-11-05 HTTP+SSE transport (GET plus an
  `endpoint` event). If a server rejects both eras, the error says so.
- **New:** the optional `TOOL_MCP_BEARER_TOKEN`, sent as
  `Authorization: Bearer`. Vendor-hosted MCP servers need auth, and the
  bridge had no way to send it.

Function names, arguments and return shapes are unchanged.

**Tests:** 23 cases against a local `ThreadingHTTPServer`:

- JSON and SSE replies, including keep-alive comments and progress
  notifications before the response
- the exact headers and `_meta` sent
- base64 sentinel encoding of header values
- `x-mcp-header` mirroring and invalid-annotation exclusion
- cursor pagination
- HeaderMismatch retry, JSON-RPC errors, `input_required`, unknown
  `resultType`, and an SSE stream that ends without a response
- UnsupportedProtocolVersion handling, both with no common version and with
  a dual-era server offering only legacy versions
- HTTP 500, which must not be mistaken for a legacy server
- the legacy handshake and session header, session expiry and
  re-initialization, a server request on SSE, and the CLI `DELETE`
- a server that rejects both eras

Sources:
- https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http.md
- https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning.md
- https://modelcontextprotocol.io/specification/2026-07-28/basic/index.md
- https://modelcontextprotocol.io/specification/2025-11-25/basic/transports.md

## langfuse - Cloud removed the paths on 2026-11-16

**Verified:** these paths were removed from Cloud on 2026-11-16:

- `POST /traces`, `/generations`, `/spans` and `/events`
- `PATCH /spans` and `/generations`
- `POST /ingestion` (the triage's suggested replacement)
- `GET /traces` and `/traces/{id}`

The documented replacements are `POST /api/public/otel/v1/traces` (OTLP/HTTP,
in JSON or protobuf) for writes and `GET /api/public/v2/observations` for
reads. `POST /scores` is unaffected. Score reads move to `GET /v3/scores`.

**Done:**

- **`create_trace`** exports an OTLP/JSON root span. It sends Basic
  `pk:sk` and `x-langfuse-ingestion-version: 4`, because without that header
  ingestion can lag by up to 10 minutes. The span carries
  `langfuse.trace.name` and `langfuse.trace.metadata.*`. The function
  returns the generated 32-hex OTel trace id.
- **`create_generation`** sends `langfuse.observation.type=generation`,
  `model.name`, `input` and `output` (JSON strings), and `usage_details`.
  Legacy usage keys (`promptTokens` and the like) are mapped to
  `input`/`output`/`total`.
- **OTLP `partialSuccess.rejectedSpans`** is raised as an error.
- **`get_trace`** pages through v2 observations by `traceId` and reads
  v3 scores. It keeps the `{id, name, metadata, observations, scores,
  createdAt}` shape, deriving name and metadata from the root observation.
- **`create_score`** keeps `POST /scores`. The documented response carries
  only `id`, so the other fields are echoed from the request.

**Behaviour changes (unavoidable):**

- Trace ids are now client-generated in OTel format (32 hex characters).
  `create_generation` rejects any other id before the network.
- Observation objects use the v2 field names.
- Self-hosted Langfuse needs a version that serves both OTLP and the v2
  observations API. Older self-hosted instances keep the old endpoints but
  are not supported by this connector anymore.

Sources:
- https://langfuse.com/faq/all/deprecated-api-migration
- https://langfuse.com/integrations/native/opentelemetry
- https://langfuse.com/docs/observability/features/trace-ids-and-distributed-tracing
- https://cloud.langfuse.com/generated/api/openapi.yml

## elevenlabs

**Verified:** `eleven_monolingual_v1` was deprecated on 2026-06-08 and
removed on 2026-07-09. The API's own TTS default became
`eleven_multilingual_v2` in May 2025. Two further bugs turned up:

- `output_format` is a query parameter, but the connector put it in the body,
  where it was silently ignored.
- Speech-to-text takes the multipart field `file`, but the connector sent
  `audio`. `scribe_v1` is deprecated.

**Done:**

- The default TTS model is now `eleven_multilingual_v2`. It is the API's
  default and one of the two models the docs recommend for quality.
  `eleven_v4` is the newer flagship.
- `output_format` moved to the query string.
- Speech-to-text sends `file` and uses `scribe_v3`.

Sources: https://elevenlabs.io/docs/changelog/2026/6/8 ,
https://elevenlabs.io/docs/overview/models ,
https://elevenlabs.io/docs/api-reference/text-to-speech/convert ,
https://elevenlabs.io/docs/api-reference/speech-to-text/convert

## firecrawl

v1 "stop[s] working on Thursday, December 10, 2026, 15:00 UTC" and then
returns 410. The connector was entirely on v1, so it was four days from the
same fate as jira in 048.

**Done:**

- All four calls moved to `/v2`.
- `allowBackwardLinks` became `crawlEntireDomain`. Both option spellings are
  accepted.
- `maxDepth` has no v2 equivalent. `maxDiscoveryDepth` counts link hops, so
  it is not substituted. `maxDepth` is dropped and reported in an additive
  `warnings` field.
- `map` link objects are flattened back to URL strings.
- In crawl status, an array `title` is handled and the `next` page URL is
  passed through.

Sources: https://docs.firecrawl.dev/migrate-to-v2 and the v2 endpoint
references.

## shopify

`2024-01` is long out of support. Shopify does not reject a retired version:
requests "fall forward to the oldest accessible stable version", so the
connector ran against an unpinned version and could break with no version
error.

**Done:** pinned `2026-10`, the latest stable version (released 2026-10-01,
supported until 2027-10-16).

**Not done: the GraphQL migration.** REST Admin has been legacy since
2024-10-01 and is still served for custom apps. A clean GraphQL port would
change every return shape: `get_product` and `get_order` return raw REST
objects in snake_case. `create_product` takes a REST `variants[]` input,
which has no single-mutation equivalent in GraphQL (`productCreate` plus
`productVariantsBulkCreate`). And `inventorySetQuantities` now requires
`changeFromQuantity` and `@idempotent`. That is a deliberate API break to
schedule, not a drift fix.

Sources: https://shopify.dev/docs/api/usage/versioning ,
https://shopify.dev/docs/api/admin-rest

## whatsapp

v18.0 expired on 2026-01-26, and v19.0 and v20.0 have expired since. v26.0
is current.

**Done:**

- Moved to v26.0, in the base URL and in `get_media`.
- Added `recipient_type: "individual"`, which the messages reference lists as
  required.

`send_template` still hard-codes `language.code: "en"`. The template docs had
moved and could not be read, so that was left alone.

Source: https://developers.facebook.com/docs/graph-api/changelog/versions ,
https://developers.facebook.com/docs/whatsapp/cloud-api/reference/messages

## pinecone

`2024-07` is outside the 12-month support window. Requests that name no
version, or a retired one, are served by the oldest supported version.

**Done:** `X-Pinecone-API-Version: 2026-07`. The shapes of upsert, query,
delete and `describe_index_stats` are unchanged in the 2026-07 reference.

Source: https://docs.pinecone.io/reference/api/versioning

## zendesk

The removal timeline is in Zendesk's own announcement:

- **2026-10-27:** accounts can no longer create API tokens.
- **2027-04-30:** "All remaining API tokens are permanently deactivated."
- Tokens unused for 30 days are deactivated even before that date.

**Done:** the auth method is now chosen by which env vars are set, in this
order:

1. `TOOL_ZENDESK_OAUTH_TOKEN` is sent as a Bearer token.
2. `TOOL_ZENDESK_CLIENT_ID` and `TOOL_ZENDESK_CLIENT_SECRET` use the
   `client_credentials` grant at `POST /oauth/tokens`.
   - The request is JSON, with `scope` taken from `TOOL_ZENDESK_OAUTH_SCOPE`
     (default `read write`).
   - The token is cached per process and re-fetched once on a 401. The grant
     issues no refresh token, and the default expiry is 30 minutes.
3. Email plus API token uses Basic `{email}/token:{token}`, unchanged. It
   works until the sunset.

Missing credentials now fail before the network. Both OAuth sets are
registered as alternative credential groups, and the new secrets are redacted.

Sources: https://support.zendesk.com/hc/en-us/articles/10851263566234 ,
https://developer.zendesk.com/api-reference/ticketing/oauth/grant_type_tokens/

## supabase

From the API keys docs: "Publishable and secret keys are short strings, not
JWTs." and "Send publishable and secret keys on the `apikey` header, not on
`Authorization: Bearer`."

**Done:** a JWT (a legacy `service_role` key) is still sent in both headers.
Any other key, such as `sb_secret_...`, is sent only as `apikey`. This
applies to REST and Storage. The legacy keys are being deprecated in early
2027.

Source: https://supabase.com/docs/guides/api/api-keys

## hubspot

HubSpot now uses date-versioned APIs, each supported for at least 18 months.
The current CRM reference documents `/crm/objects/2026-09/{object}` for list,
create and search.

**Done:**

- Moved all four calls to the dated paths. Shapes are unchanged.
- List and search now request `properties=email,firstname,lastname,company`.
  The default property set omits `company`, so that field was always empty.

**Triage correction:** no HubSpot source gives a September 2027 end date for
v3. The changelog says v1 through v3 timelines "will be announced at a later
date". The move was made because the reference now documents only dated
paths, not because of a known deadline.

`create_deal` still treats `dealstage` as optional, though the docs say it is
required on create. That was left alone to avoid an argument-contract change.

Sources: https://developers.hubspot.com/changelog/introducing-date-based-api-versioning ,
https://developers.hubspot.com/docs/api-reference/latest/crm/objects/contacts/guide

## exa

From the docs: "`POST /findSimilar` is deprecated. Search has no direct
URL-similarity equivalent. Use `/search` with a descriptive query based on
the source page." The docs also say to fetch the page with `/contents` first.

**Done:** `find_similar` now makes two calls. It fetches the page's title and
opening text with `/contents`, then calls `/search` and drops the source page
from the results. The return shape is unchanged. The API no longer returns
`score`, so it is absent.

`search` stopped sending `useAutoprompt`, which the API ignores. The argument
is kept for compatibility.

Source: https://docs.exa.ai/reference/find-similar-links

## tavily

The API reference documents only `Authorization: Bearer <token>`, and
`api_key` is not in any request schema.

**Done:** the key is sent as Bearer and no longer appears in the body.

No Tavily page says body auth stopped working, so this aligns the connector
with the documented contract; it does not fix a confirmed outage.

Source: https://docs.tavily.com/documentation/api-reference/endpoint/search

## Found while verifying the "unverified" set

- **aws-s3:**
  - **List parsing:** ListObjectsV2 orders the fields of each object as
    `Key, LastModified, ETag, …, Size`. The connector's single regex expected
    `Key, Size, LastModified`, so it read across object boundaries: every
    other object was dropped and timestamps were misattributed.
  - **Key encoding:** SigV4's UriEncode must also encode `!'()*`, which
    `encodeURIComponent` does not, so such keys failed the signature check.
  - **Fix:** each object entry is now parsed on its own, keys are encoded per
    the SigV4 spec, and an optional `continuationToken` adds pagination.
  - **Tests:** the signature is recomputed independently in Python.
- **gdrive:** Sheets were exported as `text/plain`, which the export formats
  table does not allow (CSV is the supported target). Now:
  - Each Google file type gets a supported export format.
  - Export and download errors raise instead of coming back as file content.
  - `supportsAllDrives` and `includeItemsFromAllDrives` are sent.
  - `pageSize` is capped at 1000.
- **sendgrid:**
  - `GET /marketing/contacts` returns at most 50 recent contacts, and its
    pagination is deprecated, so the connector's `page_size` was ignored.
  - Search returns at most 50 contacts.
  - Emails are stored lowercase, so mixed-case searches never matched.
  - **Fix:** `page_size` is dropped, the limit is applied client-side up to
    50, and the email term is lowercased.
- **cloudflare-workers:**
  - KV keys must be percent-encoded, but were not. They are now.
  - KV values are sent as `application/octet-stream`.
  - Namespace listing asks for `per_page=1000`; the default page is 20.
- **qdrant:** `points/search` is marked deprecated. The connector now uses
  `POST /points/query` with a `query` body, reading results from
  `result.points`. That endpoint requires Qdrant 1.10 or later.
- **sap:** the `APIKey` header is the API Hub sandbox convention. A real S/4HANA
  Cloud tenant is reached through a communication arrangement, whose inbound
  communication user authenticates with user name and password.
  - Added `TOOL_SAP_USERNAME` and `TOOL_SAP_PASSWORD`, sent as HTTP Basic.
  - Writes fetch a CSRF token and replay it with the session cookies first.
  - OData string literals are escaped and `$filter` is URL-encoded.
  - The `APIKey` path is kept for the sandbox.
  - **Confidence is moderate.** help.sap.com would not load for this check,
    and CSRF behaviour for communication users varies by scenario.
- **servicenow:** `sysparm_query` is now URL-encoded, and `created_on` is read
  from `sys_created_on`.
- **No change:**
  - `linear`: raw personal API key in `Authorization`, as documented.
  - `resend`
  - `redis`: Upstash REST.
  - `google-sheets`: `valueInputOption` is sent.
  - `gcs`: paths are correct. `list_objects` returns `nextPageToken` but
    accepts no `pageToken` (follow-up).
  - `websearch`: depends on DuckDuckGo's undocumented HTML page as rendered
    by Jina Reader. There is no contract to verify against, and it breaks if
    DuckDuckGo serves a CAPTCHA.

## abra and helios: evidence, no change (superseded by the follow-up round)

Both connectors build `${BASE_URL}/api/v1/...` paths and expect an
`{items: [...]}` response with snake_case fields. Neither matches a public
API we could find.

**abra.** It sends `/api/v1/firms`, `/issued-invoices`, `/sales-orders` and
`/store-cards` with Basic auth.

- The ABRA Gen Web API addresses business-object collections as
  `/{connection}/{collection}`. Its documentation shows `/data/firms`,
  `/data/issuedinvoices` and `/data/storecards`.
- Queries use `select`, `expand` and `where`, and fields use the
  business-object names (`Firm_ID`, `Amount`).
- Basic auth matches.
- There is no `/api/v1` prefix, no hyphenated collection names, no
  `limit`/`search`/`firm_id` parameters, and no `items` envelope.
- ABRA Flexi is a different product. Its URLs look like
  `/c/{company}/adresar.json`.
- Verdict: **partially matches ABRA Gen**. The auth and the business objects
  match; the paths, query syntax, body and response do not.
- Sources: https://help.abra.eu/cs/25.3/G3/Content/Part53_API/URI_structure.htm ,
  https://help.abra.eu/cs/24.0/G3/Content/Part53_API/authentization.htm ,
  https://help.abra.eu/cs/24.0/G3/Content/Part53_API/examples_basic_queries.htm ,
  http://podpora.flexibee.eu/en/articles/4713880-authentication

**helios.** It sends `/api/v1/contacts`, `/invoices/issued`, `/orders/sales`
and `/stock`, with a static `Authorization: Bearer <TOOL_HELIOS_API_KEY>`.

- Helios iNuvio does publish a REST API, as an OpenAPI 3.0.3 spec served by
  each Inuvio Server. It includes an issued and received invoices area.
- Auth goes through its Auth or OAuth 2 APIs. A third-party connector logs
  in at `POST /api/token` for a JWT. That is not a static API key.
- None of the connector's paths appear in any public documentation found.
- The spec pages did not render for this check, so the real invoice paths
  could not be confirmed either way.
- Verdict: **no evidence that the paths match a real public API**. The auth
  model also differs.
- Sources: https://public.helios.eu/inuvio/doc/cs/index.php?title=%C3%9Avod_-_REST_API ,
  https://github.com/keboola/component-ex-helios-inuvio

As instructed, neither connector was retired or rewritten. That is the
owner's decision. Fixing either means writing against a real tenant's API,
and for Helios, reading the OpenAPI spec of an actual Inuvio server.

## Live smoke tests that matter most

Mocked transport proves we send what the docs describe. It cannot prove the
docs are complete. Before anyone relies on these, run a live smoke test of:

1. **mcp-bridge**, against one modern and one legacy vendor MCP server. It is
   the most complex change and the one future connectors will lean on.
2. **langfuse**, to confirm OTLP ingestion lands under the returned trace id,
   and to check the v2 observations response on the account's region and
   version.
3. **sap**, with a tenant communication user: Basic auth and CSRF-protected
   writes.
4. **zendesk OAuth**, `client_credentials` with the chosen scope.
5. **firecrawl v2**, urgently, because v1 dies on 2026-12-10.
6. **exa `find_similar`**, to judge the quality of query-based similarity
   against the old endpoint.

## Follow-ups

1. ~~**Shopify GraphQL migration.**~~ Done for products in the follow-up
   round; orders and inventory stay on REST.
2. **SendGrid full contact listing** through the export job
   (`POST /v3/marketing/contacts/exports`).
3. ~~**gcs `list_objects` pagination.**~~ Done in the follow-up round.
4. **gdrive writes its service-account private key to a fixed
   `/tmp/_sa_key.pem` through the shell** before signing with `openssl`. It is
   the only connector that does this. That is a
   key-handling risk on shared hosts, not a vendor-contract issue, and was
   left for a focused change: Node's `crypto.sign` does the same job in
   process.
5. **Registry schemas for additive arguments.** `aws-s3.list_objects`'s new
   `continuationToken` is not yet declared in `registry.py`.
6. **The 048 follow-up still stands.** Nothing detects the next withdrawal.
   This round found two shutdowns (Langfuse, Firecrawl) and one silent
   fall-forward (Shopify) by reading docs by hand. A dated `api_version` per
   connector with a staleness report would turn the next one into a warning.

---

# Follow-up round (2026-12-06)

Six items from the list above and from the abra/helios section. Same method:
every change is pinned by request-shape tests that run the connector in real
Node with a recording `fetch` and assert URL, method, headers, body and the
response mapping. They are in `tests/test_connectors_049_followups.py`.
**Again, nothing was called against a live vendor or tenant.**

## abra: rewritten onto the ABRA Gen Web API

Sources: the ABRA Gen help, Part53_API (25.3), and ABRA's own Eshop Postman
collection:
https://help.abra.eu/cs/25.3/G3/Content/Part53_API/URI_structure.htm ,
https://help.abra.eu/cs/25.3/G3/Content/Part53_API/query_language.htm ,
https://help.abra.eu/cs/25.3/G3/Content/Part53_API/examples_basic_queries.htm ,
https://help.abra.eu/cs/25.3/G3/Content/Part53_API/examples_more_queries.htm ,
https://help.abra.eu/cs/25.3/G3/Content/Part53_API/examples_advanced_queries.htm ,
https://help.abra.eu/cs/25.3/G3/Content/Part53_API/authentization.htm ,
https://help.abra.eu/cs/25.3/G3/Content/Part53_API/supported_methods.htm ,
https://help.abra.eu/cs/25.3/G3/Content/TutorialAPI/TutorialAPI_basic_querying.htm ,
https://help.abra.eu/extras/eshop.postman_collection/

- URLs are `{TOOL_ABRA_BASE_URL}/{TOOL_ABRA_CONNECTION}/{collection}` with
  `select` (`as` aliases, dotted links), `where`, `orderby`, `take`. Basic auth
  over UTF-8 `login:password|token`. **New required env var
  `TOOL_ABRA_CONNECTION`** (the connection name or alias, `data` in ABRA's
  examples); new optional `TOOL_ABRA_INVOICE_DOCQUEUE_ID`. Neither is secret.
- `get_firms(query, limit)` -> `firms`, current records only
  (`Firm_ID = null and Hidden = 'N'`, as in the Postman collection). Returns
  `{id, code, name, ico, dic, email, city}`; `code` is new.
- `get_issued_invoices(firm_id, status, limit, where)` -> `issuedinvoices`.
  ABRA has no single invoice status field, so a non-empty `status` now fails
  with guidance and the new `where` argument takes an ABRA condition.
  Returns `{id, document_number, firm_name, total, currency, status: null,
  date_issued, date_due}`.
- `create_issued_invoice(firm_id, rows, due_days, docqueue_id)` -> one POST
  with `DocQueue_ID`, `Firm_ID`, `DueTerm`, `Rows`. Rows are RowType 1
  (text + amount): `TotalPrice = quantity * unit_price`, optional
  `division_id`/`vatrate_id` per row. A document queue is mandatory in ABRA;
  without one the call fails before the network. Returns
  `{id, document_number, total}`.
- `get_orders(firm_id, limit)` -> `receivedorders` (sales orders), `status` =
  `PMState_ID.Code`.
- `get_store_cards(query, store_id, limit)` -> `storesubcards` (stock per card
  and store). Returns `{id, code, name, store_id, store_name, quantity, unit}`.
- Error bodies `{title, description, error_code}` / `{error}` are surfaced.
  A `:` in the login and `;` in the password (the documented lock-connection
  separator) are refused. Response keys are matched case-insensitively.

Not grounded, needs a tenant: apostrophe escaping in string literals is not
documented, so such input is refused; whether URL `where` accepts `= null`
(the Postman collection uses it inside a JSON query); that
`Currency_ID.Code`, `Store_ID.Name`, `receivedorders.Amount` and
`StoreCard_ID.MainUnitCode` resolve; that `DueTerm` is writable on create;
a tenant may require `Period_ID` or `VATRate_ID` on rows. `take` is capped at
500 by us; the docs state no limit.

## helios: rewritten onto the Inuvio REST API

**Product: Helios iNuvio (Asseco Solutions).** The registry already said so,
and Asseco publishes the OpenAPI 3.0.3 definitions every Inuvio Server serves,
plus one definition per browse with columns and filter grammar. Every path,
parameter, column and auth step used is in them, so the connector was
rewritten, not retired. Sources:
https://public.helios.eu/inuvio/doc/cs/index.php?title=%C3%9Avod_-_REST_API ,
https://public.helios.eu/inuvio/doc/cs/index.php?title=P%C5%99ehledy_-_REST_API ,
https://public.helios.eu/inuvio/api/auth/Inuvio_doc_auth.json ,
https://public.helios.eu/inuvio/api/system/Inuvio_doc_system.json ,
https://public.helios.eu/inuvio/api/invoices/Inuvio_doc_api_invoices.json ,
https://public.helios.eu/inuvio/api/browses/doc-api-browses-{1,2,8,29,959}.json .
Keboola's open-source Inuvio extractor uses the same `/api/token` and
`/api/v1/browses/data` calls (https://github.com/keboola/component-ex-helios-inuvio),
which corroborates the reading but is not a source.

- Auth: `POST /api/token` `{username, password, windowsAuthentication}` ->
  JWT, sent as Bearer, cached per process, re-issued once on 401. **Env vars
  are now `TOOL_HELIOS_BASE_URL`, `TOOL_HELIOS_USERNAME`,
  `TOOL_HELIOS_PASSWORD` (secret, added to `_SENSITIVE_KEYS`),
  `TOOL_HELIOS_DATABASE` (dbName), optional `TOOL_HELIOS_WINDOWS_AUTH`,
  `TOOL_HELIOS_INVOICE_SERIES`.** `TOOL_HELIOS_API_KEY` is gone; set alone,
  it gives a clear error.
- Reads use browses (`GET /api/v1/browses/data/{dbName}/{n}` with `select`,
  `filter`, `orderby`, `top`): 1 Organizace, 29 Vydané faktury, 959 Došlé
  objednávky, 8 Stav skladu, 2 Kmenové karty. Names are resolved with an
  extra browse-1 `CisloOrg IN (...)` query instead of link names.
- New shapes:
  - `get_contacts` -> `{id, number, name, ico, dic, email: null, city}`;
    TabCisOrg has no e-mail column.
  - `get_invoices(contact_id, status, limit)` -> `{id, number, contact,
    contact_number, total (CZK), total_document_currency, currency, status,
    issued_on, due_on}`. `status` is derived: paid = DatUhrady set; draft =
    DatRealizace empty; overdue = realised, unpaid, Splatnost past; issued =
    the rest.
  - `create_invoice(contact_id, items, due_days, document_type)` -> Issued
    Invoices API POST, then GET by id; returns `{id, number, total[,
    warnings]}`. Items are `freeItem`s, `unit_price` is net of VAT,
    optional `vat_rate`.
  - `get_orders(status, limit)` -> `{id, number, series, contact, total,
    currency, status (Stav code), fulfilled, created_on}`.
  - `get_stock(product_code, warehouse_id, limit)` -> `{product_code,
    product_group, product_name, warehouse (IDSklad number), quantity,
    available, unit}`.

Not grounded / needs a licensed server: the System API and Issued Invoices
API licences must be active; the Kernel session timeout (the 401 retry
assumes that is how expiry shows); the exact value types of date columns;
whether the order `Stav` codes are what users filter by. The dashboard's
integration form still lists `TOOL_HELIOS_API_KEY` and lacks
`TOOL_ABRA_CONNECTION`; the dashboard was out of scope for this round.

## shopify: products on GraphQL, orders on REST

Products moved because the REST Product reference says "Listing, creating,
updating, and deleting products is deprecated as of REST API 2024-04"
(https://shopify.dev/docs/api/admin-rest/latest/resources/product). Order,
Location and InventoryLevel carry only the general "legacy" banner
(https://shopify.dev/docs/api/admin-rest), so `get_orders`, `get_order` and
`update_inventory` stay on REST 2026-10.

- `get_products` -> `products(first, query)`; `first` = limit (default 50,
  max 250, https://shopify.dev/docs/api/usage/pagination-graphql); filters
  become search syntax. Shape unchanged.
- `get_product` -> `product(id)`, mapped back to the REST object.
- `create_product` -> `productCreate` + `productVariantsBulkCreate`
  (REMOVE_STANDALONE_VARIANT) or `productVariantsBulkUpdate` for one
  option-less variant. Returns `{id, title, handle}` plus `warnings` for
  input fields with no GraphQL mapping.
- **Not mappable, absent from `get_product`:** variant `grams`, `weight`,
  `weight_unit`, `fulfillment_service`, `inventory_management`,
  `requires_shipping`, `old_inventory_quantity`, `image_id`; product
  `published_scope`; image `variant_ids`, `created_at`, `updated_at`. Image
  ids are MediaImage gids. Variants and media are read up to 250.
- Docs: the `products`, `product`, `Product`, `ProductVariant`,
  `productCreate`, `productVariantsBulkCreate`, `productVariantsBulkUpdate`,
  `ProductCreateInput`, `ProductVariantsBulkInput` pages under
  https://shopify.dev/docs/api/admin-graphql/2026-10/ .

## gcs: list_objects pages

`list_objects(bucket, prefix, max_results=100, page_token)` follows
`nextPageToken`, asking for `maxResults = min(1000, remaining)` per page, and
returns `{objects, nextPageToken}` so a caller can resume. The total is
capped at 10000 and at 100 pages. Source:
https://docs.cloud.google.com/storage/docs/json_api/v1/objects/list .

## websearch: honest failure

Not rewritten to a paid API. It still scrapes DuckDuckGo's HTML page through
Jina Reader (https://jina.ai/reader), which has no contract. It now never
returns an empty list for a broken page: `RATE_LIMIT` on 429/402,
`READER_ERROR` on other reader failures, `PAGE_SHAPE` when the page is
empty, has no result blocks, or has only ads. Every error names **tavily,
exa and firecrawl as the supported search connectors**, as does the registry
description. Three templates that use it got comments saying the same.

## Templates and hub

No bundled template or hub entry uses `abra` or `helios`. `shopify` appears
only as a `default_tools` entry (`dynamic_pricing.yaml`) and in hub
`tools_used`, and its argument names did not change. `gcs` callers that read
the old bare array now get `{objects, nextPageToken}`; no template calls
`gcs.list_objects`. The websearch templates keep their arguments.

## Live smoke tests for this round

1. **helios**, on a licensed Inuvio server: login, one browse per function,
   and one `create_invoice` in a test series.
2. **abra**, on a tenant: the `= null` firm filter, the dotted-link aliases,
   and `create_issued_invoice` with the tenant's docqueue (and period/VAT if
   required).
3. **shopify `create_product`** with options and variants, on a dev store.
