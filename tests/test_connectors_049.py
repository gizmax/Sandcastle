"""Request-shape tests for the connectors fixed in the 0.49 connector round.

Same method as tests/test_connectors_048.py: each connector runs in real Node
and we assert on exactly what it would send - URL, method, headers, body -
against shapes taken from current vendor documentation. Reasoning and source
URLs are in docs/design/049-connectors.md. No account or network is involved.

mcp-bridge is the exception to the fetch-recorder style: it is a protocol
client (SSE streams, sessions, retries), so it is exercised against a real
local HTTP server that plays a modern (2026-07-28, stateless) or a legacy
(initialize + MCP-Session-Id) Streamable HTTP MCP server.
"""

from __future__ import annotations

import base64
import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from tests.test_connectors_048 import _BASE_ENV, CONNECTORS_DIR, _node_missing

pytestmark = pytest.mark.skipif(_node_missing(), reason="node not available")


# ---------------------------------------------------------------------------
# mcp-bridge - Streamable HTTP client, modern (2026-07-28) and legacy eras
# ---------------------------------------------------------------------------

MODERN = "2026-07-28"
LEGACY = "2025-11-25"

TOOLS = [
    {
        "name": "get_weather",
        "description": "Weather",
        "inputSchema": {
            "type": "object",
            "properties": {
                "region": {"type": "string", "x-mcp-header": "Region"},
                "location": {"type": "string"},
            },
        },
    },
    {"name": "echo", "description": "Echo", "inputSchema": {"type": "object"}},
]


class McpMock:
    """A scriptable MCP server. `handler(mock, req)` returns (status, headers, body)."""

    def __init__(self, handler):
        self.handler = handler
        self.requests: list[dict] = []
        self.state: dict = {}
        mock = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):  # silence
                pass

            def _serve(self):
                length = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(length).decode() if length else ""
                req = {
                    "method": self.command,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": json.loads(raw) if raw else None,
                }
                mock.requests.append(req)
                status, headers, body = mock.handler(mock, req)
                data = body.encode() if isinstance(body, str) else (body or b"")
                self.send_response(status)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_POST = _serve
            do_GET = _serve
            do_DELETE = _serve

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/mcp"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()

    def posts(self):
        return [r for r in self.requests if r["method"] == "POST"]


def _json(obj, status=200, extra=None):
    return status, {"content-type": "application/json", **(extra or {})}, json.dumps(obj)


def _sse(messages, extra=None):
    parts = [": keep-alive\n\n"]
    for m in messages:
        parts.append(f"event: message\ndata: {json.dumps(m)}\n\n")
    return 200, {"content-type": "text/event-stream", **(extra or {})}, "".join(parts)


def _result(req, result):
    return {"jsonrpc": "2.0", "id": req["body"]["id"], "result": result}


def _modern_answer(req):
    """What a correct modern server returns for list/call/read."""
    method = req["body"]["method"]
    params = req["body"].get("params") or {}
    if method == "tools/list":
        return _result(req, {"resultType": "complete", "tools": TOOLS})
    if method == "tools/call":
        return _result(
            req,
            {
                "resultType": "complete",
                "content": [{"type": "text", "text": f"called {params['name']}"}],
            },
        )
    if method == "resources/list":
        return _result(req, {"resources": [{"uri": "file:///a", "name": "a"}]})
    if method == "resources/read":
        return _result(req, {"contents": [{"uri": params["uri"], "text": "hello"}]})
    return {"jsonrpc": "2.0", "id": req["body"]["id"], "error": {"code": -32601, "message": "nope"}}


def modern_json(mock, req):
    return _json(_modern_answer(req))


def modern_sse(mock, req):
    progress = {
        "jsonrpc": "2.0",
        "method": "notifications/progress",
        "params": {"progressToken": 1, "progress": 0.5},
    }
    return _sse([progress, _modern_answer(req)])


def legacy_server(mock, req):
    """A 2025-11-25 server: rejects session-less requests, issues a session."""
    if req["method"] == "DELETE":
        mock.state["deleted"] = req["headers"].get("mcp-session-id")
        return 200, {}, ""
    body = req["body"]
    sid = req["headers"].get("mcp-session-id")
    if body.get("method") == "initialize":
        n = mock.state.get("sessions", 0) + 1
        mock.state["sessions"] = n
        mock.state["live"] = f"sess-{n}"
        mock.state["initialized"] = False
        return _json(
            _result(
                {"body": body},
                {
                    "protocolVersion": LEGACY,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "x"},
                },
            ),
            extra={"mcp-session-id": f"sess-{n}"},
        )
    if sid is None:
        # What the reference TypeScript SDK sends: a non-modern JSON-RPC error.
        return _json(
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32000, "message": "Bad Request: No valid session ID provided"},
            },
            status=400,
        )
    if sid != mock.state.get("live"):
        return _json(
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32001, "message": "Session not found"},
            },
            status=404,
        )
    if body.get("method") == "notifications/initialized":
        mock.state["initialized"] = True
        return 202, {}, ""
    if "method" not in body:  # a client JSON-RPC response
        mock.state.setdefault("client_responses", []).append(body)
        return 202, {}, ""
    if not mock.state.get("initialized"):
        return _json(
            {
                "jsonrpc": "2.0",
                "id": body["id"],
                "error": {"code": -32600, "message": "not initialized"},
            },
            status=400,
        )
    expire = mock.state.get("expire_once")
    if expire and body["method"] == expire:
        mock.state["expire_once"] = None
        mock.state["live"] = None
        return _json(
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32001, "message": "Session not found"},
            },
            status=404,
        )
    answer = _modern_answer(req)
    answer.get("result", {}).pop("resultType", None)  # legacy results have none
    if mock.state.get("sampling_first") and body["method"] == "tools/call":
        server_req = {
            "jsonrpc": "2.0",
            "id": "srv-1",
            "method": "sampling/createMessage",
            "params": {},
        }
        return _sse([server_req, answer])
    return _sse([answer])


_MCP_DRIVER = r"""
const mod = await import(process.env.__H_CONNECTOR);
const args = JSON.parse(process.env.__H_ARGS || "[]");
const out = { ok: true, result: null, error: null };
try { out.result = await mod[process.env.__H_FN](...args); }
catch (err) { out.ok = false; out.error = err.message; }
console.log("__H_BEGIN__" + JSON.stringify(out) + "__H_END__");
"""


def run_bridge(mock: McpMock, fn: str, args=None, env=None) -> dict:
    proc_env = dict(_BASE_ENV)
    proc_env.update({"TOOL_MCP_SERVER_URL": mock.url, **(env or {})})
    proc_env.update(
        {
            "__H_CONNECTOR": str(CONNECTORS_DIR / "mcp-bridge.mjs"),
            "__H_FN": fn,
            "__H_ARGS": json.dumps(args or []),
        }
    )
    out = subprocess.run(
        ["node", "--input-type=module", "-e", _MCP_DRIVER],
        capture_output=True,
        text=True,
        timeout=60,
        env=proc_env,
    )
    if "__H_BEGIN__" not in out.stdout:
        raise AssertionError(f"no result\nstdout: {out.stdout}\nstderr: {out.stderr}")
    res = json.loads(out.stdout.split("__H_BEGIN__")[1].split("__H_END__")[0])
    res["stderr"] = out.stderr
    return res


@pytest.fixture
def mcp():
    mocks: list[McpMock] = []

    def make(handler):
        m = McpMock(handler)
        mocks.append(m)
        return m

    yield make
    for m in mocks:
        m.close()


class TestMcpBridgeModern:
    def test_list_tools_is_one_stateless_post_with_mirrored_headers(self, mcp):
        mock = mcp(modern_json)
        out = run_bridge(mock, "list_tools")
        assert out["ok"], out["error"]
        assert [t["name"] for t in out["result"]] == ["get_weather", "echo"]
        posts = mock.posts()
        assert len(posts) == 1, "modern servers need no initialize handshake"
        req = posts[0]
        h = req["headers"]
        assert h["accept"] == "application/json, text/event-stream"
        assert h["content-type"] == "application/json"
        assert h["mcp-protocol-version"] == MODERN
        assert h["mcp-method"] == "tools/list"
        assert "mcp-name" not in h
        assert "mcp-session-id" not in h
        body = req["body"]
        assert body["jsonrpc"] == "2.0" and body["method"] == "tools/list"
        meta = body["params"]["_meta"]
        assert meta["io.modelcontextprotocol/protocolVersion"] == MODERN
        assert meta["io.modelcontextprotocol/clientCapabilities"] == {}
        assert meta["io.modelcontextprotocol/clientInfo"]["name"] == "sandcastle-mcp-bridge"

    def test_call_tool_reads_sse_and_mirrors_name_and_x_mcp_header(self, mcp):
        mock = mcp(modern_sse)
        out = run_bridge(
            mock,
            "call_tool",
            ["get_weather", json.dumps({"region": "us-west1", "location": "Brno"})],
        )
        assert out["ok"], out["error"]
        assert out["result"] == {
            "tool": "get_weather",
            "isError": False,
            "text": "called get_weather",
            "rawContentCount": 1,
        }
        call = mock.posts()[-1]
        assert call["body"]["method"] == "tools/call"
        assert call["body"]["params"]["name"] == "get_weather"
        assert call["body"]["params"]["arguments"] == {"region": "us-west1", "location": "Brno"}
        h = call["headers"]
        assert h["mcp-method"] == "tools/call"
        assert h["mcp-name"] == "get_weather"
        assert h["mcp-param-region"] == "us-west1"
        assert "mcp-param-location" not in h

    def test_non_ascii_header_values_use_the_base64_sentinel(self, mcp):
        mock = mcp(modern_json)
        out = run_bridge(mock, "call_tool", ["get_weather", json.dumps({"region": "Plzeň"})])
        assert out["ok"], out["error"]
        h = mock.posts()[-1]["headers"]
        expected = base64.b64encode("Plzeň".encode()).decode()
        assert h["mcp-param-region"] == f"=?base64?{expected}?="

    def test_read_resource_sends_uri_as_mcp_name(self, mcp):
        mock = mcp(modern_json)
        out = run_bridge(mock, "read_resource", ["file:///projects/a b.json"])
        assert out["ok"], out["error"]
        assert out["result"][0]["text"] == "hello"
        h = mock.posts()[0]["headers"]
        assert h["mcp-method"] == "resources/read"
        # A space is header-safe, so the URI goes through as-is.
        assert h["mcp-name"] == "file:///projects/a b.json"

    def test_list_follows_next_cursor(self, mcp):
        def paged(mock, req):
            cursor = (req["body"].get("params") or {}).get("cursor")
            if cursor is None:
                return _json(_result(req, {"tools": [TOOLS[0]], "nextCursor": "p2"}))
            return _json(_result(req, {"tools": [TOOLS[1]]}))

        mock = mcp(paged)
        out = run_bridge(mock, "list_tools")
        assert [t["name"] for t in out["result"]] == ["get_weather", "echo"]
        assert mock.posts()[1]["body"]["params"]["cursor"] == "p2"

    def test_tool_with_invalid_x_mcp_header_is_excluded(self, mcp):
        bad = {
            "name": "bad",
            "inputSchema": {
                "type": "object",
                "properties": {"n": {"type": "number", "x-mcp-header": "N"}},
            },
        }

        def handler(mock, req):
            return _json(_result(req, {"tools": [bad, TOOLS[1]]}))

        out = run_bridge(mcp(handler), "list_tools")
        assert [t["name"] for t in out["result"]] == ["echo"]
        assert "excluding tool 'bad'" in out["stderr"]

    def test_bearer_token_is_sent_when_configured(self, mcp):
        mock = mcp(modern_json)
        run_bridge(mock, "list_tools", env={"TOOL_MCP_BEARER_TOKEN": "tok-1"})
        assert mock.posts()[0]["headers"]["authorization"] == "Bearer tok-1"

    def test_no_authorization_header_without_token(self, mcp):
        mock = mcp(modern_json)
        run_bridge(mock, "list_tools")
        assert "authorization" not in mock.posts()[0]["headers"]

    def test_header_mismatch_relists_and_retries_once(self, mcp):
        def handler(mock, req):
            if req["body"]["method"] == "tools/call" and not mock.state.get("rejected"):
                mock.state["rejected"] = True
                return _json(
                    {
                        "jsonrpc": "2.0",
                        "id": req["body"]["id"],
                        "error": {"code": -32020, "message": "Header mismatch"},
                    },
                    status=400,
                )
            return _json(_modern_answer(req))

        mock = mcp(handler)
        out = run_bridge(mock, "call_tool", ["echo", "{}"])
        assert out["ok"], out["error"]
        methods = [r["body"]["method"] for r in mock.posts()]
        assert methods == ["tools/list", "tools/call", "tools/list", "tools/call"]

    def test_jsonrpc_error_is_raised_with_code(self, mcp):
        def handler(mock, req):
            if req["body"]["method"] == "tools/call":
                return _json(
                    {
                        "jsonrpc": "2.0",
                        "id": req["body"]["id"],
                        "error": {"code": -32602, "message": "Unknown tool: nope"},
                    }
                )
            return _json(_modern_answer(req))

        out = run_bridge(mcp(handler), "call_tool", ["nope", "{}"])
        assert not out["ok"]
        assert "-32602" in out["error"] and "Unknown tool" in out["error"]

    def test_input_required_result_fails_clearly(self, mcp):
        def handler(mock, req):
            if req["body"]["method"] == "tools/call":
                return _json(
                    _result(
                        req,
                        {
                            "resultType": "input_required",
                            "inputRequests": {"a": {"method": "elicitation/create", "params": {}}},
                        },
                    )
                )
            return _json(_modern_answer(req))

        out = run_bridge(mcp(handler), "call_tool", ["echo", "{}"])
        assert not out["ok"]
        assert "elicitation/create" in out["error"]
        assert "cannot answer input requests" in out["error"]

    def test_unknown_result_type_is_invalid(self, mcp):
        def handler(mock, req):
            return _json(_result(req, {"resultType": "weird", "tools": []}))

        out = run_bridge(mcp(handler), "list_tools")
        assert not out["ok"]
        assert "resultType 'weird'" in out["error"]

    def test_unsupported_version_with_no_common_version_does_not_fall_back(self, mcp):
        def handler(mock, req):
            return _json(
                {
                    "jsonrpc": "2.0",
                    "id": req["body"]["id"],
                    "error": {
                        "code": -32022,
                        "message": "Unsupported protocol version",
                        "data": {"supported": ["2099-01-01"], "requested": MODERN},
                    },
                },
                status=400,
            )

        mock = mcp(handler)
        out = run_bridge(mock, "list_tools")
        assert not out["ok"]
        assert "2099-01-01" in out["error"]
        assert all(r["body"]["method"] != "initialize" for r in mock.posts())

    def test_http_500_is_not_mistaken_for_a_legacy_server(self, mcp):
        def handler(mock, req):
            return 500, {"content-type": "text/plain"}, "boom"

        mock = mcp(handler)
        out = run_bridge(mock, "list_tools")
        assert not out["ok"]
        assert "500" in out["error"] and "boom" in out["error"]
        assert len(mock.posts()) == 1

    def test_sse_stream_without_a_response_is_an_error(self, mcp):
        def handler(mock, req):
            return _sse([{"jsonrpc": "2.0", "method": "notifications/progress", "params": {}}])

        out = run_bridge(mcp(handler), "list_tools")
        assert not out["ok"]
        assert "without a response" in out["error"]

    def test_missing_url_fails_before_network(self):
        proc_env = dict(_BASE_ENV)
        proc_env.update(
            {
                "__H_CONNECTOR": str(CONNECTORS_DIR / "mcp-bridge.mjs"),
                "__H_FN": "list_tools",
                "__H_ARGS": "[]",
            }
        )
        out = subprocess.run(
            ["node", "--input-type=module", "-e", _MCP_DRIVER],
            capture_output=True,
            text=True,
            timeout=60,
            env=proc_env,
        )
        res = json.loads(out.stdout.split("__H_BEGIN__")[1].split("__H_END__")[0])
        assert not res["ok"] and "TOOL_MCP_SERVER_URL" in res["error"]


class TestMcpBridgeLegacy:
    def test_falls_back_to_initialize_and_carries_the_session(self, mcp):
        mock = mcp(legacy_server)
        out = run_bridge(mock, "list_tools")
        assert out["ok"], out["error"]
        assert [t["name"] for t in out["result"]] == ["get_weather", "echo"]
        posts = mock.posts()
        methods = [p["body"].get("method") for p in posts]
        assert methods == ["tools/list", "initialize", "notifications/initialized", "tools/list"]

        init = posts[1]
        assert init["body"]["params"]["protocolVersion"] == LEGACY
        assert init["body"]["params"]["clientInfo"]["name"] == "sandcastle-mcp-bridge"
        assert "mcp-session-id" not in init["headers"]
        assert init["headers"]["accept"] == "application/json, text/event-stream"

        note = posts[2]
        assert "id" not in note["body"]
        assert note["headers"]["mcp-session-id"] == "sess-1"
        assert note["headers"]["mcp-protocol-version"] == LEGACY

        req = posts[3]
        assert req["headers"]["mcp-session-id"] == "sess-1"
        assert req["headers"]["mcp-protocol-version"] == LEGACY
        assert "_meta" not in (req["body"].get("params") or {})

    def test_call_tool_on_legacy_reads_sse_result_without_result_type(self, mcp):
        mock = mcp(legacy_server)
        out = run_bridge(mock, "call_tool", ["echo", json.dumps({"x": 1})])
        assert out["ok"], out["error"]
        assert out["result"]["text"] == "called echo"
        call = mock.posts()[-1]
        assert call["body"]["method"] == "tools/call"
        assert call["body"]["params"] == {"name": "echo", "arguments": {"x": 1}}

    def test_expired_session_reinitializes_and_retries(self, mcp):
        mock = mcp(legacy_server)
        mock.state["expire_once"] = "resources/read"
        out = run_bridge(mock, "read_resource", ["file:///a"])
        assert out["ok"], out["error"]
        assert out["result"][0]["text"] == "hello"
        methods = [p["body"].get("method") for p in mock.posts()]
        assert methods.count("initialize") == 2
        assert mock.posts()[-1]["headers"]["mcp-session-id"] == "sess-2"

    def test_server_request_on_sse_is_declined_not_ignored(self, mcp):
        mock = mcp(legacy_server)
        mock.state["sampling_first"] = True
        out = run_bridge(mock, "call_tool", ["echo", "{}"])
        assert out["ok"], out["error"]
        responses = mock.state.get("client_responses", [])
        assert responses and responses[0]["id"] == "srv-1"
        assert responses[0]["error"]["code"] == -32601

    def test_dual_era_server_offering_only_legacy_versions_gets_a_handshake(self, mcp):
        def handler(mock, req):
            if (
                req["method"] == "POST"
                and req["headers"].get("mcp-method")
                and not req["headers"].get("mcp-session-id")
                and req["body"].get("method") != "initialize"
            ):
                return _json(
                    {
                        "jsonrpc": "2.0",
                        "id": req["body"]["id"],
                        "error": {
                            "code": -32022,
                            "message": "Unsupported protocol version",
                            "data": {"supported": ["2025-11-25"], "requested": MODERN},
                        },
                    },
                    status=400,
                )
            return legacy_server(mock, req)

        mock = mcp(handler)
        out = run_bridge(mock, "list_tools")
        assert out["ok"], out["error"]
        assert [p["body"].get("method") for p in mock.posts()][1] == "initialize"

    def test_cli_ends_the_legacy_session_with_delete(self, mcp):
        mock = mcp(legacy_server)
        proc_env = dict(_BASE_ENV)
        proc_env["TOOL_MCP_SERVER_URL"] = mock.url
        out = subprocess.run(
            ["node", str(CONNECTORS_DIR / "mcp-bridge.mjs"), "list_tools"],
            capture_output=True,
            text=True,
            timeout=60,
            env=proc_env,
        )
        assert out.returncode == 0, out.stderr
        assert json.loads(out.stdout)[0]["name"] == "get_weather"
        assert mock.state.get("deleted") == "sess-1"

    def test_server_that_rejects_both_eras_gets_an_explanatory_error(self, mcp):
        def handler(mock, req):
            return 405, {}, ""

        out = run_bridge(mcp(handler), "list_tools")
        assert not out["ok"]
        assert "HTTP+SSE" in out["error"]
