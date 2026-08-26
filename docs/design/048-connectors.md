# 0.48 - connector cleanup: teams, mongodb, jira, snowflake, composio

Five connectors have carried a "doesn't work" label since 0.45. The label was
inherited, not re-derived, through three roadmaps. This document establishes
what "broken" actually meant for each, against current vendor documentation,
and records what was done.

The headline: the five were not one problem. One was never broken in the way
claimed, three were broken against APIs that changed underneath them, and one
targets a product that no longer exists. Four were fixed. One was retired.

## Verdicts

| Connector | State | Evidence | Verdict |
|---|---|---|---|
| `teams` | (a) complete but unproven | Payload already matches the current Power Automate Workflows contract. Real risk was retired O365 webhook URLs failing opaquely. | **Fix** (harden + prove) |
| `jira` | (b) wrong endpoint | `GET /rest/api/3/search` removed by Atlassian, returns 410 Gone. | **Fix** |
| `snowflake` | (c) missing auth flow | Sent HTTP Basic `user:password`, which the SQL API has never accepted. | **Fix** |
| `composio` | (b) wrong API version | Built on v2 `actions`/`apps` vocabulary; v3 renamed and re-addressed everything. | **Fix** |
| `mongodb` | (b) product withdrawn | Targets the Atlas Data API, shut down 2025-09-30 with all of Atlas App Services. | **Retire** |

None of the five was a stub that logs instead of doing (d), and none was
unregistered (e) - all five were correctly wired into `registry.py` and
reachable. The failures were all external-contract failures, which is precisely
the class the CI connector job cannot see: it proves a file parses and imports,
never that the endpoint on the other end still exists.

## Why this went unnoticed for a year

`node --check` plus an `await import()` is the entire CI connector gate
(`.github/workflows/pr-tests.yml`, job `connector-syntax`). It was added after
`gmail.mjs` shipped twice with a bad import, and it is good at that job. But
every one of these five connectors passes it perfectly. A connector that
formats an immaculate request to a URL that 410s is indistinguishable, to that
job, from a healthy one.

Nothing else exercised them. Before this change there was no mocked-transport
test for any connector anywhere in the repo - `tests/test_tool_step.py` mocks
at the subprocess boundary and treats the connector as a black box emitting
JSON, and `tests/test_july_blockers.py` runs `gmail.mjs` for real but relies on
input validation throwing before the network. So "does this connector send a
request the vendor still accepts?" was a question the suite could not ask.

`tests/test_connectors_048.py` now asks it, by replacing `globalThis.fetch`
with a recorder and asserting on URL, method, auth header and body.

---

## teams - complete but unproven

**Assumed:** an incoming webhook accepting an Adaptive Card wrapped in a
message envelope.

**Verified:** correct. Power Automate Workflows webhooks expect exactly the
`{type: "message", attachments: [{contentType:
"application/vnd.microsoft.card.adaptive", content: {...}}]}` shape the
connector already emitted. This connector was very likely never broken in the
sense claimed.

**What was actually wrong:** Microsoft retired the Office 365 connector
webhooks that historically served this format. Migration to Workflows was
required by 2026-05-18, which has passed. A `*.webhook.office.com` URL in
`TOOL_TEAMS_WEBHOOK_URL` now fails as an opaque 4xx from `fetch`, and the
resulting error - a bare status code from a URL nobody logs - looks exactly
like "the connector is broken". That is the most plausible origin of the
original report.

**Done:** validate the webhook URL up front. Non-HTTPS is rejected; the retired
O365 hosts are rejected with an error that names them and says how to create a
Workflows webhook instead. Empty `text` is rejected. Request shape is now
pinned by tests.

Sources:
- https://devblogs.microsoft.com/microsoft365dev/retirement-of-office-365-connectors-within-microsoft-teams/
- https://learn.microsoft.com/en-us/microsoftteams/platform/webhooks-and-connectors/how-to/add-incoming-webhook

## jira - wrong endpoint

**Assumed:** `GET /rest/api/3/search?jql=...&maxResults=...`, response
`{issues: [...]}` with each issue carrying navigable fields.

**Verified:** that endpoint is gone. Atlassian deprecated it on 2025-05-01 and
shut it down progressively through 2025-10-31; it now returns **410 Gone**. The
replacement is `POST /rest/api/3/search/jql`, and it differs in three ways that
matter:

1. It is a POST with a JSON body, not a GET with query params.
2. Pagination is `nextPageToken`, not `startAt`/`total`.
3. **`fields` defaults to `id` only.** The old endpoint defaulted to
   `*navigable`. So a naive port that only changes the URL returns issues with
   every mapped field `undefined` - summaries blank, statuses missing - which
   is worse than a clean failure.

`create_issue`, `get_issue` and `add_comment` were and remain correct,
including the Atlassian Document Format description body that v3 requires.

**Also fixed:** with no credentials configured the connector sent
`Basic base64(":")` and got an unexplained 401. It now fails before the network
naming the missing variables.

**Done:** `search_issues` migrated, requesting `summary,status,assignee`
explicitly and returning `{issues, nextPageToken, isLast}`. A 410 from any
endpoint is now reported as a removed endpoint rather than a generic HTTP
error, so the next such withdrawal is diagnosable from the message alone.

Note: this changes `search_issues`'s return type from a bare array to an object
with pagination metadata. Callers that indexed the result directly need
`.issues`. This is a deliberate break - token pagination cannot be expressed
without it.

Sources:
- https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issue-search/
- https://community.atlassian.com/forums/Jira-articles/How-to-use-the-new-Jira-cloud-issue-search-API/ba-p/3006109

## snowflake - missing auth flow

**Assumed:** HTTP Basic with `TOOL_SNOWFLAKE_USERNAME` /
`TOOL_SNOWFLAKE_PASSWORD`.

**Verified:** the Snowflake SQL API has never accepted HTTP Basic
authentication. It takes a bearer token whose kind is declared in
`X-Snowflake-Authorization-Token-Type`. Documented kinds: `OAUTH`,
`KEYPAIR_JWT`, `PROGRAMMATIC_ACCESS_TOKEN`, and workload identity federation.
This connector could not have worked on any account, ever - it is the one of
the five that was genuinely dead on arrival rather than degraded over time.

**Two further bugs found while reading:**

- **202 was treated as success.** The SQL API returns 202 with a
  `statementHandle` when a statement is still executing; the body has no
  `data`. `resp.ok` is true for 202, so the connector returned
  `{rows: [], rowCount: 0}` for any query slow enough to go async. A silently
  empty result set is the worst possible failure for a data connector.
- **`describe_table(database, schema = "PUBLIC", table)`** put a required
  parameter after an optional one, so the natural two-argument call bound the
  table name to `schema`.

**Done:** implemented both realistic auth paths.
`TOOL_SNOWFLAKE_PAT` is sent as a typed bearer token. Otherwise
`TOOL_SNOWFLAKE_PRIVATE_KEY` (PEM, optional passphrase) is signed locally into
an RS256 JWT with `iss = ACCOUNT.USER.SHA256:<fingerprint>` and
`sub = ACCOUNT.USER`, account uppercased with any region suffix stripped, 59
minute lifetime. Password-only configuration now fails immediately with a
message saying the API does not accept it and naming what to set instead.
202 responses are polled to completion. `describe_table` handles the
two-argument call. SQL identifiers are validated and quoted rather than
interpolated raw.

The JWT is verified in tests two ways: the fingerprint is recomputed
independently in Python from the same key and compared, and the signature is
verified against the public key. This is the closest thing to proof available
without an account.

Source: https://docs.snowflake.com/en/developer-guide/sql-api/authenticating

## composio - wrong API version

**Assumed:** v2, `POST /api/v2/actions/execute` with
`{actionName, input, connectedAccountId}`, plus `/actions` and `/apps` for
discovery, authenticated with `X-API-Key`.

**Verified:** v3 renamed the entire vocabulary and re-addressed execution.
Actions became tools, apps became toolkits, and the tool moved from the body
into the path:

| v2 | v3 |
|---|---|
| `POST /api/v2/actions/execute`, tool in body | `POST /api/v3/tools/execute/{tool_slug}` |
| `GET /api/v2/actions` | `GET /api/v3/tools` |
| `GET /api/v1/apps` | `GET /api/v3/toolkits` |
| `input` | `arguments` |
| `connectedAccountId` | `connected_account_id` |
| (entities) | `user_id` |

**Done:** all four functions migrated to v3. Public function names are
unchanged (`execute_action`, `list_actions`, `list_apps`,
`get_action_schema`) so existing workflows and the registry schema keep
working; only the wire format moved. Response mapping accepts both v3 and
legacy field spellings so a partially-migrated tenant degrades to missing
fields rather than crashing. Added `TOOL_COMPOSIO_USER_ID` as an optional
default user, and `TOOL_COMPOSIO_BASE_URL` to pin a different API version
without a code change. v3 signals tool-level failure in the envelope
(`successful: false`) while returning HTTP 200, which the connector now checks.

**Unresolved, and important:** `composio` is also a step type, and the step
type is implemented separately in Python at
`src/sandcastle/engine/executor.py:4184`, hitting the same dead v2 endpoint.
**That file is owned by another workstream this cycle and was not touched**, so
the `tool: composio` path is fixed while the `type: composio` step path is
still on v2. See follow-ups.

**Template impact:** exactly one bundled template uses the composio step type,
`workflows/case-studies/clay-sculptor-gtm.yaml`. Because composio was fixed
rather than retired, no validation guard was needed and the template parses,
validates and resolves unchanged. Had it been retired, the step type would have
needed a run-time error rather than a parse-time one to avoid breaking
validation of that file.

Sources:
- https://docs.composio.dev/docs/migration-guide/new-sdk
- https://docs.composio.dev/reference/v3

## mongodb - retired

**Assumed:** the MongoDB Atlas Data API at
`https://data.mongodb-api.com/app/data-api/endpoint/data/v1`, with
`api-key` header and `/action/find`, `/action/insertOne`, `/action/updateMany`,
`/action/aggregate`.

**Verified:** MongoDB deprecated the Data API and HTTPS Endpoints and shut them
down on **2025-09-30**, together with the entire Atlas App Services platform.
The host does not serve these endpoints. The request shapes the connector emits
were correct for the API it targeted; the API is simply gone.

**Why retire rather than fix:** there is no HTTP replacement. MongoDB's own
guidance is to use a driver. A rewrite means depending on the `mongodb` npm
package and changing the credential contract from
`TOOL_MONGODB_URI` + `TOOL_MONGODB_API_KEY` to a single connection string.
Adding a runtime npm dependency to the connector layer is a deliberate
architectural decision - only `browser.mjs` (playwright) does it today - and
the package is not installed in this environment, so it could not be written
against a working import, let alone tested. That is beyond this cycle.

**Done:** the connector file stays, with a header explaining the shutdown and
what reviving it requires. Every exported function throws
`connector 'mongodb' is unavailable: ...` naming the reason and pointing here.
It throws at *call* time, not import time, so the CI import job stays green.
CLI dispatch exits 1 with the same message on stderr, which is what
`_execute_tool_step` surfaces to the run.

The registry entry stays too, marked with a new `retired_reason` field, so a
workflow naming `mongodb` gets the explanation rather than "unknown tool". It
is excluded from `ACTIVE_TOOLS`, which is the number now advertised.

Sources:
- https://www.mongodb.com/community/forums/t/mongodb-atlas-data-api-and-custom-https-endpoints-end-of-life-and-deprecation/296686
- https://www.mongodb.com/docs/atlas/app-services/data-api/

---

## Are these five special, or the worst of a class?

They are the worst of a class, and the class is large. A quick read across the
other 59 connectors finds the same structural exposure everywhere: every one
hardcodes a vendor base URL and an API version, none is exercised against a
mocked transport, and nothing anywhere tracks whether the version it pins is
still current. `salesforce.mjs` pins `/services/data/v59.0`, `hubspot.mjs`
`/crm/v3`, `zendesk.mjs` `/api/v2`, `stripe.mjs` `/v1`. These work today
because those vendors keep old versions alive for years, which is a property of
the vendors and not of our code.

One is worth flagging now: **`shopify.mjs` pins `API_VERSION = "2024-01"`**.
Shopify releases quarterly and supports each version for twelve months, so that
version is long past its supported window. It was not in scope here and was not
verified against Shopify's docs, so this is a lead rather than a finding - but
it is the same shape as `jira` and deserves checking before it becomes another
year of hearsay.

What made these five visible is that their
vendors were unusually aggressive - MongoDB withdrew a product, Atlassian
deleted an endpoint, Composio renamed its domain model, Microsoft retired a
webhook generation - while Snowflake's was simply never right. The healthy
majority is healthy by the grace of vendor conservatism. The mocked-transport
harness added here is the reusable part of this work; extending it connector by
connector is how the class gets addressed, and that is a bigger job than 0.48.

## Counts corrected

The advertised number was 64 and is now **63**: 64 registry entries minus the
retired `mongodb`. `len(TOOL_REGISTRY)` remains 64 by design.

| Claim | Where | Was | Now |
|---|---|---|---|
| connector count | `README.md` (7 places) | 64 | 63 |
| connector count | `llms.txt` (2 places) | 60+ | 63 |
| connector count | `site/llms.txt` (2 places) | 64 | 63 |
| connector count | `site/index.html` (2), `site/pricing/index.html` | 64 | 63 |
| connector count | `site/compare/index.html` (4 places) | 64 | 63 |
| operation count | `site/compare/index.html` (2 places) | 229 | 225 |
| connector count | `docs/tool-examples-convention.md` | 64 | 63 |
| Data category table | `README.md` | lists MongoDB | MongoDB removed, retirement noted below the table |

`229 operations` turned out to be accurate - the registry declares exactly 229
functions - so it was corrected to 225 rather than deleted, counting active
tools only.

Deliberately left alone: `site/launch/product-hunt.md` (62) and the 0.22
entries in `CHANGELOG.md` and `site/whatsnew/index.html` (63) are dated
artifacts that were true when written. `docs/2026-stack-audit.md` records what
a past audit sampled. Rewriting history to match the present would make those
documents lie about when things changed.

The root `llms.txt` and `site/llms.txt` have diverged on other numbers too -
the root still claims 165 built-in templates where the site says 283 (248 built
in plus 35 contributed). That is outside this workstream but wants fixing.

## Follow-ups

1. **The composio step type is still on v2.**
   `_execute_composio_step` in `engine/executor.py` duplicates the connector's
   logic in Python and still posts to `https://backend.composio.dev/api/v2/actions/execute`
   with `actionName`/`input`/`connectedAccountId`. That file was off limits this
   cycle. Until it is migrated, `type: composio` steps are broken while
   `tool: composio` works - an inconsistency worth closing quickly. The
   duplication itself is the deeper bug: the step type should call the
   connector rather than reimplement it.
2. **Extend mocked-transport coverage.** `call_connector()` in
   `tests/test_connectors_048.py` works for any connector. The dated-API-version
   connectors named above are the obvious next targets.
3. **Reconsider a driver-based mongodb.** If the connector layer ever accepts
   npm dependencies more broadly, mongodb is a clean candidate. Retirement was a
   scope judgement, not a permanent verdict.
4. **Retirement is not surfaced in the API or dashboard.** `retired_reason`
   exists in the registry but `ToolResponse` in `api/schemas.py` does not expose
   it, so the dashboard still lists mongodb as a normal, merely unconfigured
   tool, and `GET /api/tools` returns it indistinguishably from a working one.
   Plumbing it through means touching `api/schemas.py` and the `/tools` handler,
   which was deliberately left alone this cycle to avoid colliding with other
   work in `routes.py`. The only edit made there was three additive entries in
   `_SENSITIVE_KEYS` so the new Snowflake credentials are redacted.
5. **Nothing detects the next withdrawal.** Every connector still pins a vendor
   API version with no expiry signal. A periodic job that fetches vendor
   deprecation feeds, or even a dated `api_version` field per connector with a
   staleness report, would turn the next one of these into a warning instead of
   a year of hearsay.
