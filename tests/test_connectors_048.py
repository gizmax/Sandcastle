"""Request-shape tests for the connectors triaged in 0.48.

The CI connector job only proves a .mjs file parses and imports. That caught
gmail.mjs shipping a bad import, but it cannot catch a connector that is
syntactically perfect and talks to an endpoint the vendor deleted - which is
exactly how teams/mongodb/jira/snowflake/composio sat "broken" since 0.45.

These tests run each connector in real Node with `globalThis.fetch` replaced by
a recorder, so they assert on what the connector *would send*: the URL, the
method, the auth header, and the JSON body. No account or network is involved.
The expected shapes are taken from current vendor documentation; the reasoning
and source URLs are in docs/design/048-connectors.md.

Retired connectors are covered too: the assertion is that calling one raises an
explicit, named error rather than failing somewhere downstream.
"""

from __future__ import annotations

import base64
import json
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parent.parent
CONNECTORS_DIR = REPO_ROOT / "src" / "sandcastle" / "engine" / "tools" / "connectors"

# Enough PATH for node plus the OS plumbing it needs; nothing else leaks in, so
# a connector cannot accidentally pass because the developer had a real
# credential exported.
_BASE_ENV = {"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"}

# A recorder installed over globalThis.fetch before the connector is imported.
# Connectors read credentials into module-level consts at import time, so env
# must be set on the subprocess rather than mutated later.
_HARNESS = r"""
const CONNECTOR = process.env.__H_CONNECTOR;
const FN = process.env.__H_FN;
const ARGS = JSON.parse(process.env.__H_ARGS || "[]");
const RESPONSES = JSON.parse(process.env.__H_RESPONSES || "[]");

const calls = [];
let i = 0;
globalThis.fetch = async (url, opts = {}) => {
  const headers = {};
  for (const [k, v] of Object.entries(opts.headers || {})) headers[k.toLowerCase()] = v;
  const body = opts.body;
  let json = null;
  if (typeof body === "string") { try { json = JSON.parse(body); } catch { /* not json */ } }
  calls.push({
    url: String(url),
    method: opts.method || "GET",
    headers,
    body: typeof body === "string" ? body : null,
    json,
  });
  const spec = RESPONSES[i] || RESPONSES[RESPONSES.length - 1] || { status: 200, body: {} };
  i++;
  const text = typeof spec.body === "string" ? spec.body : JSON.stringify(spec.body ?? {});
  return new Response(text, {
    status: spec.status ?? 200,
    headers: { "content-type": "application/json", ...(spec.headers || {}) },
  });
};

const mod = await import(CONNECTOR);
const out = { calls: [], ok: true, result: null, error: null };
try {
  out.result = await mod[FN](...ARGS);
} catch (err) {
  out.ok = false;
  out.error = err.message;
}
out.calls = calls;
console.log("__H_BEGIN__" + JSON.stringify(out) + "__H_END__");
"""


def _node_missing() -> bool:
    try:
        subprocess.run(["node", "--version"], capture_output=True, check=True)
    except Exception:
        return True
    return False


pytestmark = pytest.mark.skipif(_node_missing(), reason="node not available")


def call_connector(
    connector: str,
    fn: str,
    args: list | None = None,
    env: dict | None = None,
    responses: list | None = None,
) -> dict:
    """Invoke one connector function with a mocked transport.

    Returns {"calls": [...], "ok": bool, "result": Any, "error": str|None} where
    each call is {"url", "method", "headers" (lowercased), "body", "json"}.
    """
    proc_env = dict(_BASE_ENV)
    proc_env.update(env or {})
    proc_env.update(
        {
            "__H_CONNECTOR": str(CONNECTORS_DIR / f"{connector}.mjs"),
            "__H_FN": fn,
            "__H_ARGS": json.dumps(args or []),
            "__H_RESPONSES": json.dumps(
                responses if responses is not None else [{"status": 200, "body": {}}]
            ),
        }
    )
    out = subprocess.run(
        ["node", "--input-type=module", "-e", _HARNESS],
        capture_output=True,
        text=True,
        timeout=90,
        env=proc_env,
    )
    if "__H_BEGIN__" not in out.stdout:
        raise AssertionError(
            f"harness produced no result for {connector}.{fn}\n"
            f"stdout: {out.stdout}\nstderr: {out.stderr}"
        )
    return json.loads(out.stdout.split("__H_BEGIN__")[1].split("__H_END__")[0])


# ---------------------------------------------------------------------------
# jira - GET /rest/api/3/search was removed by Atlassian (410 Gone)
# ---------------------------------------------------------------------------

JIRA_ENV = {
    "TOOL_JIRA_API_TOKEN": "tok123",
    "TOOL_JIRA_BASE_URL": "https://acme.atlassian.net",
    "TOOL_JIRA_EMAIL": "bot@acme.com",
}


class TestJiraRequestShape:
    def test_search_uses_the_replacement_endpoint(self):
        """The old GET /search now returns 410; /search/jql is a POST."""
        out = call_connector(
            "jira",
            "search_issues",
            ["project = ENG", 5],
            env=JIRA_ENV,
            responses=[{"status": 200, "body": {"issues": [], "isLast": True}}],
        )
        assert out["ok"], out["error"]
        call = out["calls"][0]
        assert call["url"] == "https://acme.atlassian.net/rest/api/3/search/jql"
        assert call["method"] == "POST"
        assert "/search?" not in call["url"]

    def test_search_requests_fields_explicitly(self):
        """/search/jql returns only id unless fields are named, unlike /search."""
        out = call_connector(
            "jira",
            "search_issues",
            ["project = ENG", 5],
            env=JIRA_ENV,
            responses=[{"status": 200, "body": {"issues": [], "isLast": True}}],
        )
        body = out["calls"][0]["json"]
        assert body["jql"] == "project = ENG"
        assert body["maxResults"] == 5
        assert set(body["fields"]) == {"summary", "status", "assignee"}

    def test_search_paginates_with_next_page_token(self):
        """startAt is gone; the new endpoint is token-paginated."""
        out = call_connector(
            "jira",
            "search_issues",
            ["project = ENG", 5, "tok-abc"],
            env=JIRA_ENV,
            responses=[
                {"status": 200, "body": {"issues": [], "nextPageToken": "tok-def"}}
            ],
        )
        assert out["calls"][0]["json"]["nextPageToken"] == "tok-abc"
        assert "startAt" not in out["calls"][0]["json"]
        assert out["result"]["nextPageToken"] == "tok-def"
        assert out["result"]["isLast"] is False

    def test_search_maps_documented_response_fields(self):
        out = call_connector(
            "jira",
            "search_issues",
            ["project = ENG"],
            env=JIRA_ENV,
            responses=[
                {
                    "status": 200,
                    "body": {
                        "issues": [
                            {
                                "key": "ENG-1",
                                "fields": {
                                    "summary": "Fix it",
                                    "status": {"name": "Open"},
                                    "assignee": {"displayName": "Ann"},
                                },
                            }
                        ],
                        "isLast": True,
                    },
                }
            ],
        )
        assert out["result"]["issues"] == [
            {"key": "ENG-1", "summary": "Fix it", "status": "Open", "assignee": "Ann"}
        ]
        assert out["result"]["isLast"] is True

    def test_basic_auth_header_is_email_colon_token(self):
        out = call_connector(
            "jira", "search_issues", ["x"], env=JIRA_ENV,
            responses=[{"status": 200, "body": {"issues": []}}],
        )
        auth = out["calls"][0]["headers"]["authorization"]
        assert auth.startswith("Basic ")
        decoded = base64.b64decode(auth.split(" ", 1)[1]).decode()
        assert decoded == "bot@acme.com:tok123"

    def test_missing_credentials_fail_before_any_request(self):
        """Without a token the old code sent Basic base64(":") and got a 401."""
        out = call_connector(
            "jira", "search_issues", ["x"], env={"TOOL_JIRA_BASE_URL": ""},
        )
        assert not out["ok"]
        assert "not configured" in out["error"]
        assert out["calls"] == [], "must not reach the network unconfigured"

    def test_410_gone_is_reported_as_a_removed_endpoint(self):
        out = call_connector(
            "jira",
            "search_issues",
            ["x"],
            env=JIRA_ENV,
            responses=[{"status": 410, "body": {"errorMessages": ["Gone"]}}],
        )
        assert not out["ok"]
        assert "410" in out["error"]
        assert "removed" in out["error"].lower()

    def test_create_issue_posts_adf_description(self):
        """Jira v3 takes Atlassian Document Format, not a plain string."""
        out = call_connector(
            "jira",
            "create_issue",
            ["ENG", "Summary", "Body text"],
            env=JIRA_ENV,
            responses=[{"status": 201, "body": {"key": "ENG-9", "id": "1", "self": "u"}}],
        )
        assert out["ok"], out["error"]
        call = out["calls"][0]
        assert call["url"] == "https://acme.atlassian.net/rest/api/3/issue"
        fields = call["json"]["fields"]
        assert fields["project"] == {"key": "ENG"}
        assert fields["description"]["type"] == "doc"
        assert fields["description"]["version"] == 1
        assert (
            fields["description"]["content"][0]["content"][0]["text"] == "Body text"
        )


# ---------------------------------------------------------------------------
# snowflake - the SQL API never accepted Basic username/password auth
# ---------------------------------------------------------------------------

SNOWFLAKE_PAT_ENV = {
    "TOOL_SNOWFLAKE_ACCOUNT": "acme-x1",
    "TOOL_SNOWFLAKE_USERNAME": "bot",
    "TOOL_SNOWFLAKE_WAREHOUSE": "WH1",
    "TOOL_SNOWFLAKE_PAT": "pat_abc",
}

_OK_RESULT = {
    "status": 200,
    "body": {
        "resultSetMetaData": {"numRows": 1, "rowType": [{"name": "C1"}]},
        "data": [["1"]],
    },
}


def _rsa_key_pem() -> str:
    """Generate a throwaway RSA key for the key-pair auth tests."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()


def _fingerprint(pem: str) -> str:
    """SHA256:<base64> over the DER SPKI public key - Snowflake's format."""
    import hashlib

    from cryptography.hazmat.primitives import serialization

    key = serialization.load_pem_private_key(pem.encode(), password=None)
    der = key.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return "SHA256:" + base64.b64encode(hashlib.sha256(der).digest()).decode()


def _jwt_parts(token: str) -> tuple[dict, dict]:
    head, payload, _sig = token.split(".")

    def dec(seg: str) -> dict:
        return json.loads(base64.urlsafe_b64decode(seg + "=" * (-len(seg) % 4)))

    return dec(head), dec(payload)


class TestSnowflakeAuth:
    def test_pat_is_sent_as_a_typed_bearer_token(self):
        out = call_connector(
            "snowflake", "execute_query", ["SELECT 1"],
            env=SNOWFLAKE_PAT_ENV, responses=[_OK_RESULT],
        )
        assert out["ok"], out["error"]
        headers = out["calls"][0]["headers"]
        assert headers["authorization"] == "Bearer pat_abc"
        assert headers["x-snowflake-authorization-token-type"] == "PROGRAMMATIC_ACCESS_TOKEN"

    def test_no_basic_auth_is_ever_sent(self):
        """The old connector sent Basic user:password, which the API rejects."""
        out = call_connector(
            "snowflake", "execute_query", ["SELECT 1"],
            env=SNOWFLAKE_PAT_ENV, responses=[_OK_RESULT],
        )
        assert not out["calls"][0]["headers"]["authorization"].startswith("Basic ")

    def test_statement_posts_to_the_documented_endpoint(self):
        out = call_connector(
            "snowflake", "execute_query", ["SELECT 1", "DB", "SCH", 10],
            env=SNOWFLAKE_PAT_ENV, responses=[_OK_RESULT],
        )
        call = out["calls"][0]
        assert call["url"] == "https://acme-x1.snowflakecomputing.com/api/v2/statements"
        assert call["method"] == "POST"
        assert call["json"] == {
            "statement": "SELECT 1",
            "timeout": 60,
            "warehouse": "WH1",
            "database": "DB",
            "schema": "SCH",
        }

    def test_keypair_jwt_claims_match_snowflake_spec(self):
        """iss is ACCOUNT.USER.SHA256:<fp>, sub is ACCOUNT.USER, both uppercase."""
        pem = _rsa_key_pem()
        env = {
            "TOOL_SNOWFLAKE_ACCOUNT": "acme-x1.us-east-1",
            "TOOL_SNOWFLAKE_USERNAME": "bot",
            "TOOL_SNOWFLAKE_WAREHOUSE": "WH1",
            "TOOL_SNOWFLAKE_PRIVATE_KEY": pem,
        }
        out = call_connector(
            "snowflake", "execute_query", ["SELECT 1"], env=env, responses=[_OK_RESULT]
        )
        assert out["ok"], out["error"]
        headers = out["calls"][0]["headers"]
        assert headers["x-snowflake-authorization-token-type"] == "KEYPAIR_JWT"
        token = headers["authorization"].removeprefix("Bearer ")
        head, payload = _jwt_parts(token)
        assert head == {"alg": "RS256", "typ": "JWT"}
        # Region suffix is stripped and the account is uppercased.
        assert payload["sub"] == "ACME-X1.BOT"
        assert payload["iss"] == f"ACME-X1.BOT.{_fingerprint(pem)}"
        assert payload["exp"] > payload["iat"]
        assert payload["exp"] - payload["iat"] <= 3600, "Snowflake caps JWTs at 1 hour"

    def test_keypair_jwt_signature_verifies(self):
        pem = _rsa_key_pem()
        env = {
            "TOOL_SNOWFLAKE_ACCOUNT": "acme",
            "TOOL_SNOWFLAKE_USERNAME": "bot",
            "TOOL_SNOWFLAKE_WAREHOUSE": "WH1",
            "TOOL_SNOWFLAKE_PRIVATE_KEY": pem,
        }
        out = call_connector(
            "snowflake", "execute_query", ["SELECT 1"], env=env, responses=[_OK_RESULT]
        )
        token = out["calls"][0]["headers"]["authorization"].removeprefix("Bearer ")
        head_b64, payload_b64, sig_b64 = token.split(".")

        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding

        key = serialization.load_pem_private_key(pem.encode(), password=None)
        sig = base64.urlsafe_b64decode(sig_b64 + "=" * (-len(sig_b64) % 4))
        # Raises InvalidSignature if the connector signed anything else.
        key.public_key().verify(
            sig,
            f"{head_b64}.{payload_b64}".encode(),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )

    def test_password_only_config_fails_with_an_explicit_message(self):
        """Password auth is what the connector used to do and it cannot work."""
        out = call_connector(
            "snowflake",
            "execute_query",
            ["SELECT 1"],
            env={
                "TOOL_SNOWFLAKE_ACCOUNT": "acme",
                "TOOL_SNOWFLAKE_USERNAME": "bot",
                "TOOL_SNOWFLAKE_WAREHOUSE": "WH1",
                "TOOL_SNOWFLAKE_PASSWORD": "hunter2",
            },
        )
        assert not out["ok"]
        assert "TOOL_SNOWFLAKE_PAT" in out["error"]
        assert "does not accept" in out["error"]
        assert out["calls"] == []

    def test_202_is_polled_rather_than_read_as_an_empty_result(self):
        """A 202 carries a statementHandle, not rows; the old code returned []."""
        out = call_connector(
            "snowflake",
            "execute_query",
            ["SELECT 1"],
            env=SNOWFLAKE_PAT_ENV,
            responses=[
                {"status": 202, "body": {"statementHandle": "h-1"}},
                _OK_RESULT,
            ],
        )
        assert out["ok"], out["error"]
        assert len(out["calls"]) == 2
        assert out["calls"][1]["url"].endswith("/api/v2/statements/h-1")
        assert out["calls"][1]["method"] == "GET"
        assert out["result"]["rows"] == [["1"]]

    def test_identifiers_with_quotes_are_rejected(self):
        out = call_connector(
            "snowflake", "describe_table", ['DB"; DROP TABLE X; --', "PUBLIC", "T"],
            env=SNOWFLAKE_PAT_ENV, responses=[_OK_RESULT],
        )
        assert not out["ok"]
        assert "Invalid database" in out["error"]
        assert out["calls"] == []

    def test_describe_table_accepts_two_positional_arguments(self):
        """schema sits before table, so (database, table) must still work."""
        out = call_connector(
            "snowflake", "describe_table", ["DB", "T"],
            env=SNOWFLAKE_PAT_ENV, responses=[_OK_RESULT],
        )
        assert out["ok"], out["error"]
        assert out["calls"][0]["json"]["statement"] == 'DESCRIBE TABLE "DB"."PUBLIC"."T"'


# ---------------------------------------------------------------------------
# composio - v2 vocabulary (actions/apps) was replaced by v3 (tools/toolkits)
# ---------------------------------------------------------------------------

COMPOSIO_ENV = {"TOOL_COMPOSIO_API_KEY": "ck_123"}


class TestComposioV3:
    def test_execute_addresses_the_tool_in_the_path(self):
        out = call_connector(
            "composio",
            "execute_action",
            ["HACKERNEWS_GET_USER", {"username": "pg"}],
            env=COMPOSIO_ENV,
            responses=[{"status": 200, "body": {"successful": True, "data": {"karma": 1}}}],
        )
        assert out["ok"], out["error"]
        call = out["calls"][0]
        assert call["url"] == (
            "https://backend.composio.dev/api/v3/tools/execute/HACKERNEWS_GET_USER"
        )
        assert call["method"] == "POST"
        assert "/api/v2/" not in call["url"]

    def test_execute_body_uses_v3_field_names(self):
        out = call_connector(
            "composio",
            "execute_action",
            ["SLACK_SEND", {"text": "hi"}, "ca_abc"],
            env={**COMPOSIO_ENV, "TOOL_COMPOSIO_USER_ID": "user-9"},
            responses=[{"status": 200, "body": {"successful": True, "data": {}}}],
        )
        body = out["calls"][0]["json"]
        assert body["arguments"] == {"text": "hi"}
        assert body["connected_account_id"] == "ca_abc"
        assert body["user_id"] == "user-9"
        # v2 spellings must be gone.
        assert "input" not in body
        assert "actionName" not in body
        assert "connectedAccountId" not in body

    def test_api_key_header_is_lowercase_x_api_key(self):
        out = call_connector(
            "composio", "execute_action", ["T", {}],
            env=COMPOSIO_ENV,
            responses=[{"status": 200, "body": {"successful": True, "data": {}}}],
        )
        assert out["calls"][0]["headers"]["x-api-key"] == "ck_123"
        assert "authorization" not in out["calls"][0]["headers"]

    def test_unsuccessful_envelope_raises(self):
        """v3 reports tool failure in the body while returning HTTP 200."""
        out = call_connector(
            "composio",
            "execute_action",
            ["T", {}],
            env=COMPOSIO_ENV,
            responses=[{"status": 200, "body": {"successful": False, "error": "no auth"}}],
        )
        assert not out["ok"]
        assert "no auth" in out["error"]

    def test_list_actions_hits_tools_and_filters_by_toolkit(self):
        out = call_connector(
            "composio", "list_actions", ["github", 5],
            env=COMPOSIO_ENV,
            responses=[{"status": 200, "body": {"items": []}}],
        )
        url = out["calls"][0]["url"]
        assert url.startswith("https://backend.composio.dev/api/v3/tools?")
        assert "toolkit_slug=github" in url
        assert "appName" not in url

    def test_list_apps_hits_toolkits(self):
        out = call_connector(
            "composio", "list_apps", [5], env=COMPOSIO_ENV,
            responses=[{"status": 200, "body": {"items": []}}],
        )
        assert "/api/v3/toolkits?" in out["calls"][0]["url"]

    def test_missing_api_key_fails_before_any_request(self):
        out = call_connector("composio", "list_apps", [5], env={})
        assert not out["ok"]
        assert "TOOL_COMPOSIO_API_KEY" in out["error"]
        assert out["calls"] == []


# ---------------------------------------------------------------------------
# teams - the payload was right; the failure mode was retired webhook URLs
# ---------------------------------------------------------------------------

WORKFLOW_URL = (
    "https://prod-12.westus.logic.azure.com:443/workflows/abc/triggers/manual/paths/invoke"
)


class TestTeamsWebhook:
    def test_posts_an_adaptive_card_envelope(self):
        out = call_connector(
            "teams", "send_message", ["Deploy finished", "Release 0.48"],
            env={"TOOL_TEAMS_WEBHOOK_URL": WORKFLOW_URL},
            responses=[{"status": 202, "body": {}}],
        )
        assert out["ok"], out["error"]
        call = out["calls"][0]
        assert call["url"] == WORKFLOW_URL
        assert call["method"] == "POST"
        payload = call["json"]
        assert payload["type"] == "message"
        attachment = payload["attachments"][0]
        assert attachment["contentType"] == "application/vnd.microsoft.card.adaptive"
        card = attachment["content"]
        assert card["type"] == "AdaptiveCard"
        assert card["$schema"] == "http://adaptivecards.io/schemas/adaptive-card.json"
        assert [b["text"] for b in card["body"]] == ["Release 0.48", "Deploy finished"]

    def test_title_is_omitted_when_not_given(self):
        out = call_connector(
            "teams", "send_message", ["just text"],
            env={"TOOL_TEAMS_WEBHOOK_URL": WORKFLOW_URL},
            responses=[{"status": 202, "body": {}}],
        )
        body = out["calls"][0]["json"]["attachments"][0]["content"]["body"]
        assert len(body) == 1
        assert body[0]["text"] == "just text"
        assert body[0]["wrap"] is True

    @pytest.mark.parametrize(
        "url",
        [
            "https://acme.webhook.office.com/webhookb2/abc/IncomingWebhook/def",
            "https://outlook.office.com/webhook/abc",
        ],
    )
    def test_retired_o365_webhook_urls_are_rejected_with_guidance(self, url):
        """These hosts served the connector webhooks Microsoft retired."""
        out = call_connector(
            "teams", "send_message", ["hi"], env={"TOOL_TEAMS_WEBHOOK_URL": url},
        )
        assert not out["ok"]
        assert "retired" in out["error"].lower()
        assert "Workflows" in out["error"]
        assert out["calls"] == []

    def test_non_https_webhook_is_rejected(self):
        out = call_connector(
            "teams", "send_message", ["hi"],
            env={"TOOL_TEAMS_WEBHOOK_URL": "http://example.com/hook"},
        )
        assert not out["ok"]
        assert "https" in out["error"]
        assert out["calls"] == []

    def test_missing_webhook_fails_before_any_request(self):
        out = call_connector("teams", "send_message", ["hi"], env={})
        assert not out["ok"]
        assert "TOOL_TEAMS_WEBHOOK_URL" in out["error"]
        assert out["calls"] == []


# ---------------------------------------------------------------------------
# mongodb - retired; must fail fast and say so
# ---------------------------------------------------------------------------

class TestMongodbRetired:
    @pytest.mark.parametrize(
        "fn,args",
        [
            ("find_documents", ["db", "coll"]),
            ("insert_document", ["db", "coll", {"a": 1}]),
            ("update_document", ["db", "coll", {}, {}]),
            ("aggregate", ["db", "coll", []]),
        ],
    )
    def test_every_function_raises_the_unavailable_error(self, fn, args):
        out = call_connector(
            "mongodb",
            fn,
            args,
            env={"TOOL_MONGODB_URI": "cluster0", "TOOL_MONGODB_API_KEY": "k"},
        )
        assert not out["ok"]
        assert "connector 'mongodb' is unavailable" in out["error"]
        assert "Atlas Data API" in out["error"]
        assert "docs/design/048-connectors.md" in out["error"]
        assert out["calls"] == [], "a retired connector must not touch the network"

    def test_module_still_imports_cleanly(self):
        """CI imports every connector; retirement must not break that job."""
        proc = subprocess.run(
            [
                "node",
                "--input-type=module",
                "-e",
                f"await import({str(CONNECTORS_DIR / 'mongodb.mjs')!r}); console.log('OK')",
            ],
            capture_output=True,
            text=True,
            timeout=60,
            env=_BASE_ENV,
        )
        assert proc.returncode == 0, proc.stderr
        assert "OK" in proc.stdout

    def test_cli_dispatch_exits_nonzero_with_the_reason(self):
        """The tool step reports a connector's stderr on a non-zero exit."""
        proc = subprocess.run(
            ["node", str(CONNECTORS_DIR / "mongodb.mjs"), "find_documents", "db", "c"],
            capture_output=True,
            text=True,
            timeout=60,
            env=_BASE_ENV,
        )
        assert proc.returncode == 1
        assert "connector 'mongodb' is unavailable" in proc.stderr

    def test_file_keeps_a_revival_header(self):
        """Retirement should be a diff to undo, not archaeology."""
        source = (CONNECTORS_DIR / "mongodb.mjs").read_text(encoding="utf-8")
        assert "RETIRED" in source
        assert "WHAT REVIVING IT TAKES" in source
        assert "mongodb npm driver" in source


# ---------------------------------------------------------------------------
# Registry-level view of retirement
# ---------------------------------------------------------------------------

class TestRetirementRegistry:
    def test_mongodb_is_marked_retired(self):
        from sandcastle.engine.tools.registry import TOOL_REGISTRY

        tool = TOOL_REGISTRY["mongodb"]
        assert tool.retired is True
        assert "Atlas Data API" in tool.retired_reason
        assert "048-connectors.md" in tool.retired_reason

    def test_retired_tool_stays_resolvable(self):
        """Naming it must yield the reason, not "unknown tool"."""
        from sandcastle.engine.tools.registry import KNOWN_TOOLS, get_tool, retired_reason

        assert "mongodb" in KNOWN_TOOLS
        assert get_tool("mongodb").name == "mongodb"
        assert retired_reason("mongodb")

    def test_active_tools_excludes_retired(self):
        from sandcastle.engine.tools.registry import (
            ACTIVE_TOOLS,
            RETIRED_TOOLS,
            TOOL_REGISTRY,
        )

        assert RETIRED_TOOLS == {"mongodb"}
        assert "mongodb" not in ACTIVE_TOOLS
        assert len(ACTIVE_TOOLS) == len(TOOL_REGISTRY) - len(RETIRED_TOOLS)

    def test_active_tools_is_the_advertised_number(self):
        """The number in README/site/llms.txt. Change both or neither."""
        from sandcastle.engine.tools.registry import ACTIVE_TOOLS

        assert len(ACTIVE_TOOLS) == 63

    def test_fixed_connectors_are_not_retired(self):
        from sandcastle.engine.tools.registry import TOOL_REGISTRY

        for name in ("teams", "jira", "snowflake", "composio"):
            assert not TOOL_REGISTRY[name].retired, f"{name} was fixed, not retired"

    def test_snowflake_no_longer_advertises_password_auth(self):
        """The credential contract must match what the SQL API accepts."""
        from sandcastle.engine.tools.registry import TOOL_REGISTRY

        tool = TOOL_REGISTRY["snowflake"]
        assert "TOOL_SNOWFLAKE_PASSWORD" not in tool.credential_env_vars
        assert "TOOL_SNOWFLAKE_PAT" in tool.credential_env_vars
        assert any(
            "TOOL_SNOWFLAKE_PRIVATE_KEY" in group
            for group in tool.alternative_credential_env_vars
        )
