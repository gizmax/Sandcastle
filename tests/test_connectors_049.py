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


# ---------------------------------------------------------------------------
# Fetch-recorder harness (048 style) that also records multipart bodies
# ---------------------------------------------------------------------------

_HARNESS = r"""
const RESPONSES = JSON.parse(process.env.__H_RESPONSES || "[]");
const calls = [];
let i = 0;
globalThis.fetch = async (url, opts = {}) => {
  const headers = {};
  const src = opts.headers || {};
  const entries = typeof src.entries === "function" && !(src.constructor === Object)
    ? [...src.entries()] : Object.entries(src);
  for (const [k, v] of entries) headers[k.toLowerCase()] = v;
  const body = opts.body;
  let json = null, form = null;
  if (typeof body === "string") { try { json = JSON.parse(body); } catch { /* not json */ } }
  if (body instanceof FormData) {
    form = {};
    for (const [k, v] of body.entries()) {
      form[k] = typeof v === "string" ? v : { filename: v.name, size: v.size, type: v.type };
    }
  }
  calls.push({
    url: String(url), method: opts.method || "GET", headers,
    body: typeof body === "string" ? body : null, json, form,
  });
  const spec = RESPONSES[i] || RESPONSES[RESPONSES.length - 1] || { status: 200, body: {} };
  i++;
  const text = typeof spec.body === "string" ? spec.body : JSON.stringify(spec.body ?? {});
  return new Response(spec.status === 204 ? null : text, {
    status: spec.status ?? 200,
    headers: { "content-type": "application/json", ...(spec.headers || {}) },
  });
};
const mod = await import(process.env.__H_CONNECTOR);
const out = { calls: [], ok: true, result: null, error: null };
try { out.result = await mod[process.env.__H_FN](...JSON.parse(process.env.__H_ARGS || "[]")); }
catch (err) { out.ok = false; out.error = err.message; }
out.calls = calls;
console.log("__H_BEGIN__" + JSON.stringify(out) + "__H_END__");
"""


def call(connector, fn, args=None, env=None, responses=None) -> dict:
    """Like test_connectors_048.call_connector, plus `form` for multipart bodies."""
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
        raise AssertionError(f"no result for {connector}.{fn}\n{out.stdout}\n{out.stderr}")
    return json.loads(out.stdout.split("__H_BEGIN__")[1].split("__H_END__")[0])


# ---------------------------------------------------------------------------
# elevenlabs - eleven_monolingual_v1 removed 2026-07-09
# ---------------------------------------------------------------------------

ELEVEN_ENV = {"TOOL_ELEVENLABS_API_KEY": "xi-key"}


class TestElevenLabs:
    def test_tts_default_model_is_no_longer_the_removed_one(self):
        out = call("elevenlabs", "text_to_speech", ["Hello", "voice123"], env=ELEVEN_ENV)
        assert out["ok"], out["error"]
        c = out["calls"][0]
        assert c["url"] == "https://api.elevenlabs.io/v1/text-to-speech/voice123"
        assert c["method"] == "POST"
        assert c["headers"]["xi-api-key"] == "xi-key"
        assert c["json"] == {
            "text": "Hello",
            "model_id": "eleven_multilingual_v2",
            "voice_settings": {"stability": 0.5, "similarity_boost": 0.75},
        }

    def test_tts_output_format_is_a_query_parameter(self):
        out = call(
            "elevenlabs",
            "text_to_speech",
            ["Hi", "v1", json.dumps({"output_format": "mp3_22050_32", "model_id": "eleven_v4"})],
            env=ELEVEN_ENV,
        )
        c = out["calls"][0]
        assert (
            c["url"] == "https://api.elevenlabs.io/v1/text-to-speech/v1?output_format=mp3_22050_32"
        )
        assert "output_format" not in c["json"]
        assert c["json"]["model_id"] == "eleven_v4"

    def test_stt_sends_file_field_and_current_model(self):
        out = call(
            "elevenlabs",
            "speech_to_text",
            ["https://example.com/a.mp3"],
            env=ELEVEN_ENV,
            responses=[
                {"status": 200, "body": "AUDIO"},
                {"status": 200, "body": {"text": "hi", "language_code": "en"}},
            ],
        )
        assert out["ok"], out["error"]
        stt = out["calls"][1]
        assert stt["url"] == "https://api.elevenlabs.io/v1/speech-to-text"
        assert stt["headers"]["xi-api-key"] == "xi-key"
        assert set(stt["form"]) == {"file", "model_id"}
        assert stt["form"]["model_id"] == "scribe_v3"
        assert stt["form"]["file"]["filename"] == "audio.mp3"
        assert out["result"] == {"text": "hi", "language": "en"}


# ---------------------------------------------------------------------------
# langfuse - Cloud removed POST /traces, /generations, /ingestion and
# GET /traces/{id} on 2026-11-16; writes go to OTLP, reads to v2 observations
# ---------------------------------------------------------------------------

LANGFUSE_ENV = {
    "TOOL_LANGFUSE_PUBLIC_KEY": "pk-lf-1",
    "TOOL_LANGFUSE_SECRET_KEY": "sk-lf-1",
    "TOOL_LANGFUSE_HOST": "https://cloud.langfuse.com",
}
_LF_AUTH = "Basic " + base64.b64encode(b"pk-lf-1:sk-lf-1").decode()


def _span(call_rec):
    rs = call_rec["json"]["resourceSpans"]
    assert len(rs) == 1
    spans = rs[0]["scopeSpans"][0]["spans"]
    assert len(spans) == 1
    return spans[0]


def _attrs(span):
    out = {}
    for a in span["attributes"]:
        v = a["value"]
        out[a["key"]] = next(iter(v.values()))
    return out


class TestLangfuse:
    def test_create_trace_exports_an_otlp_root_span(self):
        out = call(
            "langfuse",
            "create_trace",
            ["checkout", json.dumps({"env": "prod"})],
            env=LANGFUSE_ENV,
        )
        assert out["ok"], out["error"]
        assert len(out["calls"]) == 1
        c = out["calls"][0]
        assert c["url"] == "https://cloud.langfuse.com/api/public/otel/v1/traces"
        assert c["method"] == "POST"
        assert c["headers"]["authorization"] == _LF_AUTH
        assert c["headers"]["content-type"] == "application/json"
        assert c["headers"]["x-langfuse-ingestion-version"] == "4"
        span = _span(c)
        assert span["name"] == "checkout"
        assert len(span["traceId"]) == 32 and int(span["traceId"], 16)
        assert len(span["spanId"]) == 16
        assert "parentSpanId" not in span
        attrs = _attrs(span)
        assert attrs["langfuse.trace.name"] == "checkout"
        assert attrs["langfuse.trace.metadata.env"] == "prod"
        assert out["result"] == {
            "id": span["traceId"],
            "name": "checkout",
            "metadata": {"env": "prod"},
        }

    def test_removed_endpoints_are_not_called(self):
        out = call("langfuse", "create_trace", ["t"], env=LANGFUSE_ENV)
        for c in out["calls"]:
            assert "/api/public/traces" not in c["url"]
            assert "/api/public/ingestion" not in c["url"]

    def test_create_generation_exports_a_generation_span(self):
        trace_id = "0af7651916cd43dd8448eb211c80319c"
        out = call(
            "langfuse",
            "create_generation",
            [
                trace_id,
                "llm-call",
                "claude-x",
                json.dumps({"q": "hi"}),
                json.dumps("hello"),
                json.dumps({"promptTokens": 3, "completionTokens": 5, "totalTokens": 8}),
            ],
            env=LANGFUSE_ENV,
        )
        assert out["ok"], out["error"]
        c = out["calls"][0]
        assert c["url"] == "https://cloud.langfuse.com/api/public/otel/v1/traces"
        span = _span(c)
        assert span["traceId"] == trace_id
        assert span["name"] == "llm-call"
        attrs = _attrs(span)
        assert attrs["langfuse.observation.type"] == "generation"
        assert attrs["langfuse.observation.model.name"] == "claude-x"
        assert json.loads(attrs["langfuse.observation.input"]) == {"q": "hi"}
        assert json.loads(attrs["langfuse.observation.output"]) == "hello"
        assert json.loads(attrs["langfuse.observation.usage_details"]) == {
            "input": 3,
            "output": 5,
            "total": 8,
        }
        assert out["result"] == {"id": span["spanId"], "traceId": trace_id, "name": "llm-call"}

    def test_create_generation_rejects_a_non_otel_trace_id_before_network(self):
        out = call(
            "langfuse",
            "create_generation",
            ["not-a-trace", "g", "m", "{}", "{}"],
            env=LANGFUSE_ENV,
        )
        assert not out["ok"]
        assert "32 hex" in out["error"]
        assert out["calls"] == []

    def test_partial_success_rejection_is_an_error(self):
        out = call(
            "langfuse",
            "create_trace",
            ["t"],
            env=LANGFUSE_ENV,
            responses=[
                {
                    "status": 200,
                    "body": {"partialSuccess": {"rejectedSpans": 1, "errorMessage": "bad span"}},
                }
            ],
        )
        assert not out["ok"]
        assert "bad span" in out["error"]

    def test_create_score_is_unchanged_and_echoes_inputs(self):
        out = call(
            "langfuse",
            "create_score",
            ["abc", "quality", "0.9", "good"],
            env=LANGFUSE_ENV,
            responses=[{"status": 200, "body": {"id": "s1"}}],
        )
        assert out["ok"], out["error"]
        c = out["calls"][0]
        assert c["url"] == "https://cloud.langfuse.com/api/public/scores"
        assert c["json"] == {"traceId": "abc", "name": "quality", "value": 0.9, "comment": "good"}
        assert out["result"] == {"id": "s1", "traceId": "abc", "name": "quality", "value": 0.9}

    def test_get_trace_reads_v2_observations_and_v3_scores(self):
        obs_root = {
            "id": "r1",
            "traceId": "t1",
            "type": "SPAN",
            "name": "checkout",
            "traceName": "checkout",
            "parentObservationId": None,
            "startTime": "2026-12-01T10:00:00Z",
            "metadata": {"env": "prod"},
        }
        obs_gen = {
            "id": "g1",
            "traceId": "t1",
            "type": "GENERATION",
            "parentObservationId": "r1",
            "startTime": "2026-12-01T10:00:01Z",
        }
        out = call(
            "langfuse",
            "get_trace",
            ["t1"],
            env=LANGFUSE_ENV,
            responses=[
                {"status": 200, "body": {"data": [obs_gen], "meta": {"cursor": "c2"}}},
                {"status": 200, "body": {"data": [obs_root], "meta": {}}},
                {"status": 200, "body": {"data": [{"id": "s1", "value": 1}], "meta": {}}},
            ],
        )
        assert out["ok"], out["error"]
        urls = [c["url"] for c in out["calls"]]
        assert urls[0].startswith("https://cloud.langfuse.com/api/public/v2/observations?")
        assert "traceId=t1" in urls[0] and "limit=1000" in urls[0]
        assert "fields=core%2Cbasic" in urls[0]
        assert "cursor=c2" in urls[1]
        assert urls[2] == "https://cloud.langfuse.com/api/public/v3/scores?traceId=t1&limit=100"
        assert all("/api/public/traces/" not in u for u in urls)
        r = out["result"]
        assert r["id"] == "t1"
        assert r["name"] == "checkout"
        assert r["metadata"] == {"env": "prod"}
        assert [o["id"] for o in r["observations"]] == ["r1", "g1"]
        assert r["scores"] == [{"id": "s1", "value": 1}]
        assert r["createdAt"] == "2026-12-01T10:00:00Z"

    def test_get_trace_with_no_observations_is_not_found(self):
        out = call(
            "langfuse",
            "get_trace",
            ["t9"],
            env=LANGFUSE_ENV,
            responses=[{"status": 200, "body": {"data": [], "meta": {}}}],
        )
        assert not out["ok"]
        assert "not found" in out["error"]


# ---------------------------------------------------------------------------
# shopify - 2024-01 retired; pin the current stable version
# ---------------------------------------------------------------------------

SHOPIFY_ENV = {"TOOL_SHOPIFY_STORE": "acme", "TOOL_SHOPIFY_ACCESS_TOKEN": "shpat_x"}


class TestShopify:
    def test_get_products_uses_current_stable_version(self):
        # Products moved to GraphQL in the follow-up round (REST product
        # endpoints are deprecated since 2024-04); the version pin still holds.
        # Request shape: tests/test_connectors_049_followups.py::TestShopifyGraphQL.
        out = call(
            "shopify",
            "get_products",
            [{"limit": 5}],
            env=SHOPIFY_ENV,
            responses=[{"status": 200, "body": {"data": {"products": {"nodes": []}}}}],
        )
        assert out["ok"], out["error"]
        c = out["calls"][0]
        assert c["url"] == "https://acme.myshopify.com/admin/api/2026-10/graphql.json"
        assert c["headers"]["x-shopify-access-token"] == "shpat_x"

    def test_no_call_uses_the_retired_version(self):
        out = call(
            "shopify",
            "update_inventory",
            ["123", "7"],
            env=SHOPIFY_ENV,
            responses=[
                {"status": 200, "body": {"locations": [{"id": 9}]}},
                {"status": 200, "body": {"inventory_level": {"available": 7}}},
            ],
        )
        assert out["ok"], out["error"]
        urls = [c["url"] for c in out["calls"]]
        assert urls == [
            "https://acme.myshopify.com/admin/api/2026-10/locations.json",
            "https://acme.myshopify.com/admin/api/2026-10/inventory_levels/set.json",
        ]
        assert out["calls"][1]["json"] == {
            "location_id": 9,
            "inventory_item_id": "123",
            "available": 7,
        }


# ---------------------------------------------------------------------------
# whatsapp - Graph API v18.0 expired 2026-01-26
# ---------------------------------------------------------------------------

WA_ENV = {"TOOL_WHATSAPP_TOKEN": "EAAG", "TOOL_WHATSAPP_PHONE_ID": "1055"}
_WA_OK = [{"status": 200, "body": {"messages": [{"id": "wamid.1"}]}}]


class TestWhatsApp:
    def test_send_message_uses_current_graph_version(self):
        out = call("whatsapp", "send_message", ["420777", "Ahoj"], env=WA_ENV, responses=_WA_OK)
        assert out["ok"], out["error"]
        c = out["calls"][0]
        assert c["url"] == "https://graph.facebook.com/v26.0/1055/messages"
        assert c["method"] == "POST"
        assert c["headers"]["authorization"] == "Bearer EAAG"
        assert c["json"] == {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": "420777",
            "type": "text",
            "text": {"body": "Ahoj"},
        }
        assert out["result"] == {"message_id": "wamid.1", "status": "sent", "to": "420777"}

    def test_template_and_media_carry_recipient_type(self):
        t = call("whatsapp", "send_template", ["1", "hello", ["x"]], env=WA_ENV, responses=_WA_OK)
        m = call(
            "whatsapp",
            "send_media",
            ["1", "https://e.com/a.png", "cap"],
            env=WA_ENV,
            responses=_WA_OK,
        )
        for out in (t, m):
            assert out["calls"][0]["url"] == "https://graph.facebook.com/v26.0/1055/messages"
            assert out["calls"][0]["json"]["recipient_type"] == "individual"
        assert m["calls"][0]["json"]["image"] == {"link": "https://e.com/a.png", "caption": "cap"}

    def test_get_media_uses_current_graph_version(self):
        out = call(
            "whatsapp",
            "get_media",
            ["777"],
            env=WA_ENV,
            responses=[{"status": 200, "body": {"url": "u", "mime_type": "image/png"}}],
        )
        assert out["calls"][0]["url"] == "https://graph.facebook.com/v26.0/777"
        assert all("v18.0" not in c["url"] for c in out["calls"])


# ---------------------------------------------------------------------------
# pinecone - X-Pinecone-API-Version 2024-07 is past its support window
# ---------------------------------------------------------------------------

PINECONE_ENV = {
    "TOOL_PINECONE_API_KEY": "pc-key",
    "TOOL_PINECONE_INDEX_HOST": "https://idx-abc.svc.pinecone.io/",
}


class TestPinecone:
    def test_query_sends_current_api_version_and_documented_body(self):
        out = call(
            "pinecone",
            "query",
            [[0.1, 0.2], 3, {"genre": {"$eq": "x"}}],
            env=PINECONE_ENV,
            responses=[{"status": 200, "body": {"matches": [{"id": "a", "score": 0.9}]}}],
        )
        assert out["ok"], out["error"]
        c = out["calls"][0]
        assert c["url"] == "https://idx-abc.svc.pinecone.io/query"
        assert c["headers"]["api-key"] == "pc-key"
        assert c["headers"]["x-pinecone-api-version"] == "2026-07"
        assert c["json"] == {
            "vector": [0.1, 0.2],
            "topK": 3,
            "includeMetadata": True,
            "filter": {"genre": {"$eq": "x"}},
        }
        assert out["result"] == {"matches": [{"id": "a", "score": 0.9}]}

    @pytest.mark.parametrize(
        "fn,args,path",
        [
            ("upsert", [[{"id": "a", "values": [0.1]}]], "/vectors/upsert"),
            ("delete_vectors", [["a"]], "/vectors/delete"),
            ("describe_index", [], "/describe_index_stats"),
        ],
    )
    def test_every_call_carries_the_version(self, fn, args, path):
        out = call("pinecone", fn, args, env=PINECONE_ENV)
        c = out["calls"][0]
        assert c["url"] == f"https://idx-abc.svc.pinecone.io{path}"
        assert c["method"] == "POST"
        assert c["headers"]["x-pinecone-api-version"] == "2026-07"


# ---------------------------------------------------------------------------
# zendesk - API tokens: none new since 2026-10-27, all disabled 2027-04-30
# ---------------------------------------------------------------------------

_ZD_TICKET = {"status": 201, "body": {"ticket": {"id": 5, "url": "u", "status": "new"}}}


class TestZendeskAuth:
    def test_oauth_access_token_is_sent_as_bearer(self):
        out = call(
            "zendesk",
            "create_ticket",
            ["Help", "Body", "high"],
            env={"TOOL_ZENDESK_SUBDOMAIN": "acme", "TOOL_ZENDESK_OAUTH_TOKEN": "oat-1"},
            responses=[_ZD_TICKET],
        )
        assert out["ok"], out["error"]
        assert len(out["calls"]) == 1
        c = out["calls"][0]
        assert c["url"] == "https://acme.zendesk.com/api/v2/tickets.json"
        assert c["headers"]["authorization"] == "Bearer oat-1"
        assert c["json"] == {
            "ticket": {"subject": "Help", "description": "Body", "priority": "high"}
        }

    def test_client_credentials_fetches_a_token_first(self):
        env = {
            "TOOL_ZENDESK_SUBDOMAIN": "acme",
            "TOOL_ZENDESK_CLIENT_ID": "cid",
            "TOOL_ZENDESK_CLIENT_SECRET": "csec",
        }
        out = call(
            "zendesk",
            "create_ticket",
            ["Help", "Body"],
            env=env,
            responses=[
                {"status": 201, "body": {"access_token": "at-9", "token_type": "bearer"}},
                _ZD_TICKET,
            ],
        )
        assert out["ok"], out["error"]
        tok, req = out["calls"]
        assert tok["url"] == "https://acme.zendesk.com/oauth/tokens"
        assert tok["method"] == "POST"
        assert "authorization" not in tok["headers"]
        assert tok["json"] == {
            "grant_type": "client_credentials",
            "client_id": "cid",
            "client_secret": "csec",
            "scope": "read write",
        }
        assert req["headers"]["authorization"] == "Bearer at-9"

    def test_client_credentials_refetches_once_on_401(self):
        env = {
            "TOOL_ZENDESK_SUBDOMAIN": "acme",
            "TOOL_ZENDESK_CLIENT_ID": "cid",
            "TOOL_ZENDESK_CLIENT_SECRET": "csec",
            "TOOL_ZENDESK_OAUTH_SCOPE": "tickets:read",
        }
        out = call(
            "zendesk",
            "get_tickets",
            [],
            env=env,
            responses=[
                {"status": 201, "body": {"access_token": "old"}},
                {"status": 401, "body": {"error": "expired"}},
                {"status": 201, "body": {"access_token": "new"}},
                {"status": 200, "body": {"tickets": []}},
            ],
        )
        assert out["ok"], out["error"]
        assert [c["url"].split(".com")[1] for c in out["calls"]] == [
            "/oauth/tokens",
            "/api/v2/tickets.json?per_page=20",
            "/oauth/tokens",
            "/api/v2/tickets.json?per_page=20",
        ]
        assert out["calls"][0]["json"]["scope"] == "tickets:read"
        assert out["calls"][3]["headers"]["authorization"] == "Bearer new"

    def test_api_token_path_still_works_until_sunset(self):
        out = call(
            "zendesk",
            "update_ticket",
            ["5", "solved"],
            env={
                "TOOL_ZENDESK_SUBDOMAIN": "acme",
                "TOOL_ZENDESK_EMAIL": "a@acme.com",
                "TOOL_ZENDESK_API_TOKEN": "tok",
            },
            responses=[{"status": 200, "body": {"ticket": {"id": 5, "status": "solved"}}}],
        )
        assert out["ok"], out["error"]
        c = out["calls"][0]
        assert c["url"] == "https://acme.zendesk.com/api/v2/tickets/5.json"
        assert c["method"] == "PUT"
        auth = c["headers"]["authorization"]
        assert auth.startswith("Basic ")
        assert base64.b64decode(auth.split(" ", 1)[1]).decode() == "a@acme.com/token:tok"

    def test_oauth_wins_when_both_are_set(self):
        out = call(
            "zendesk",
            "get_tickets",
            [],
            env={
                "TOOL_ZENDESK_SUBDOMAIN": "acme",
                "TOOL_ZENDESK_EMAIL": "a@acme.com",
                "TOOL_ZENDESK_API_TOKEN": "tok",
                "TOOL_ZENDESK_OAUTH_TOKEN": "oat",
            },
            responses=[{"status": 200, "body": {"tickets": []}}],
        )
        assert out["calls"][0]["headers"]["authorization"] == "Bearer oat"

    def test_unconfigured_fails_before_network(self):
        out = call("zendesk", "get_tickets", [], env={"TOOL_ZENDESK_SUBDOMAIN": "acme"})
        assert not out["ok"]
        assert "not configured" in out["error"]
        assert out["calls"] == []

    def test_registry_accepts_the_oauth_credential_sets(self):
        from sandcastle.engine.tools.registry import TOOL_REGISTRY

        tool = TOOL_REGISTRY["zendesk"]
        assert ["TOOL_ZENDESK_SUBDOMAIN", "TOOL_ZENDESK_OAUTH_TOKEN"] in (
            tool.alternative_credential_env_vars
        )
        assert [
            "TOOL_ZENDESK_SUBDOMAIN",
            "TOOL_ZENDESK_CLIENT_ID",
            "TOOL_ZENDESK_CLIENT_SECRET",
        ] in tool.alternative_credential_env_vars


# ---------------------------------------------------------------------------
# supabase - sb_secret_ keys are not JWTs and must not be sent as Bearer
# ---------------------------------------------------------------------------

_LEGACY_JWT = "eyJhbGciOiJIUzI1NiJ9.eyJyb2xlIjoic2VydmljZV9yb2xlIn0.c2lnbmF0dXJl"


class TestSupabaseKeys:
    def test_secret_key_goes_only_in_apikey(self):
        out = call(
            "supabase",
            "query",
            ["orders", json.dumps({"select": "id", "limit": 2})],
            env={
                "TOOL_SUPABASE_URL": "https://xyz.supabase.co",
                "TOOL_SUPABASE_SERVICE_KEY": "sb_secret_abc123",
            },
            responses=[{"status": 200, "body": []}],
        )
        assert out["ok"], out["error"]
        c = out["calls"][0]
        assert c["url"].startswith("https://xyz.supabase.co/rest/v1/orders?")
        assert c["headers"]["apikey"] == "sb_secret_abc123"
        assert "authorization" not in c["headers"]

    def test_legacy_jwt_key_keeps_bearer(self):
        out = call(
            "supabase",
            "rpc",
            ["do_it", "{}"],
            env={
                "TOOL_SUPABASE_URL": "https://xyz.supabase.co",
                "TOOL_SUPABASE_SERVICE_KEY": _LEGACY_JWT,
            },
            responses=[{"status": 200, "body": {}}],
        )
        c = out["calls"][0]
        assert c["url"] == "https://xyz.supabase.co/rest/v1/rpc/do_it"
        assert c["headers"]["apikey"] == _LEGACY_JWT
        assert c["headers"]["authorization"] == f"Bearer {_LEGACY_JWT}"

    def test_storage_upload_with_secret_key_has_no_bearer(self):
        out = call(
            "supabase",
            "upload_file",
            ["docs", "a.txt", base64.b64encode(b"hi").decode(), "text/plain"],
            env={
                "TOOL_SUPABASE_URL": "https://xyz.supabase.co",
                "TOOL_SUPABASE_SERVICE_KEY": "sb_secret_abc123",
            },
            responses=[{"status": 200, "body": {"Key": "docs/a.txt"}}],
        )
        assert out["ok"], out["error"]
        c = out["calls"][0]
        assert c["url"] == "https://xyz.supabase.co/storage/v1/object/docs/a.txt"
        assert c["headers"]["apikey"] == "sb_secret_abc123"
        assert "authorization" not in c["headers"]


# ---------------------------------------------------------------------------
# hubspot - /crm/v3/objects -> date-versioned /crm/objects/2026-09
# ---------------------------------------------------------------------------

HUBSPOT_ENV = {"TOOL_HUBSPOT_API_KEY": "pat-na1-x"}
_HS_CONTACT = {
    "id": "1",
    "properties": {"email": "a@b.cz", "firstname": "A", "lastname": "B", "company": "C"},
}


class TestHubSpot:
    def test_search_uses_date_versioned_path_and_requests_properties(self):
        out = call(
            "hubspot",
            "get_contacts",
            ["b.cz", 5],
            env=HUBSPOT_ENV,
            responses=[{"status": 200, "body": {"results": [_HS_CONTACT]}}],
        )
        assert out["ok"], out["error"]
        c = out["calls"][0]
        assert c["url"] == "https://api.hubapi.com/crm/objects/2026-09/contacts/search"
        assert c["method"] == "POST"
        assert c["headers"]["authorization"] == "Bearer pat-na1-x"
        assert c["json"] == {
            "filterGroups": [
                {
                    "filters": [
                        {"propertyName": "email", "operator": "CONTAINS_TOKEN", "value": "b.cz"}
                    ]
                }
            ],
            "properties": ["email", "firstname", "lastname", "company"],
            "limit": 5,
        }
        assert out["result"] == [
            {"id": "1", "email": "a@b.cz", "firstname": "A", "lastname": "B", "company": "C"}
        ]

    def test_list_uses_date_versioned_path(self):
        out = call(
            "hubspot",
            "get_contacts",
            [],
            env=HUBSPOT_ENV,
            responses=[{"status": 200, "body": {"results": []}}],
        )
        assert out["calls"][0]["url"] == (
            "https://api.hubapi.com/crm/objects/2026-09/contacts"
            "?limit=20&properties=email,firstname,lastname,company"
        )

    def test_create_contact_and_deal_use_date_versioned_paths(self):
        c = call(
            "hubspot",
            "create_contact",
            ["a@b.cz", "A"],
            env=HUBSPOT_ENV,
            responses=[{"status": 201, "body": _HS_CONTACT}],
        )
        assert c["calls"][0]["url"] == "https://api.hubapi.com/crm/objects/2026-09/contacts"
        assert c["calls"][0]["json"] == {"properties": {"email": "a@b.cz", "firstname": "A"}}
        d = call(
            "hubspot",
            "create_deal",
            ["Big", 100, "default", "appointmentscheduled"],
            env=HUBSPOT_ENV,
            responses=[{"status": 201, "body": {"id": "9", "properties": {"dealname": "Big"}}}],
        )
        assert d["calls"][0]["url"] == "https://api.hubapi.com/crm/objects/2026-09/deals"
        assert d["calls"][0]["json"] == {
            "properties": {
                "dealname": "Big",
                "amount": "100",
                "pipeline": "default",
                "dealstage": "appointmentscheduled",
            }
        }
        assert d["result"] == {"id": "9", "dealname": "Big"}


# ---------------------------------------------------------------------------
# firecrawl - v1 stops working 2026-12-10; v2 renames crawl options
# ---------------------------------------------------------------------------

FC_ENV = {"TOOL_FIRECRAWL_API_KEY": "fc-key"}


class TestFirecrawlV2:
    def test_scrape_posts_to_v2(self):
        out = call(
            "firecrawl",
            "scrape",
            ["https://example.com", json.dumps({"formats": ["markdown"]})],
            env=FC_ENV,
            responses=[
                {
                    "status": 200,
                    "body": {"success": True, "data": {"markdown": "# Hi", "metadata": {}}},
                }
            ],
        )
        assert out["ok"], out["error"]
        c = out["calls"][0]
        assert c["url"] == "https://api.firecrawl.dev/v2/scrape"
        assert c["headers"]["authorization"] == "Bearer fc-key"
        assert c["json"] == {"url": "https://example.com", "formats": ["markdown"]}
        assert out["result"]["markdown"] == "# Hi"

    def test_crawl_renames_allow_backward_links_and_drops_max_depth(self):
        out = call(
            "firecrawl",
            "crawl",
            [
                "https://example.com",
                json.dumps({"limit": 10, "allowBackwardLinks": True, "maxDepth": 2}),
            ],
            env=FC_ENV,
            responses=[{"status": 200, "body": {"success": True, "id": "c1", "url": "u"}}],
        )
        assert out["ok"], out["error"]
        c = out["calls"][0]
        assert c["url"] == "https://api.firecrawl.dev/v2/crawl"
        assert c["json"] == {"url": "https://example.com", "limit": 10, "crawlEntireDomain": True}
        assert out["result"]["id"] == "c1"
        assert "maxDepth" in out["result"]["warnings"][0]

    def test_crawl_status_handles_v2_shapes(self):
        out = call(
            "firecrawl",
            "get_crawl_status",
            ["c1"],
            env=FC_ENV,
            responses=[
                {
                    "status": 200,
                    "body": {
                        "status": "scraping",
                        "total": 2,
                        "completed": 1,
                        "creditsUsed": 1,
                        "next": "https://api.firecrawl.dev/v2/crawl/c1?skip=1",
                        "data": [
                            {
                                "markdown": "x",
                                "metadata": {"url": "https://e.com/a", "title": ["A", "B"]},
                            }
                        ],
                    },
                }
            ],
        )
        assert out["ok"], out["error"]
        assert out["calls"][0]["url"] == "https://api.firecrawl.dev/v2/crawl/c1"
        assert out["result"]["data"] == [{"url": "https://e.com/a", "markdown": "x", "title": "A"}]
        assert out["result"]["next"].endswith("skip=1")

    def test_map_returns_urls_from_link_objects(self):
        out = call(
            "firecrawl",
            "map",
            ["https://example.com"],
            env=FC_ENV,
            responses=[
                {
                    "status": 200,
                    "body": {
                        "success": True,
                        "links": [
                            {"url": "https://e.com/a", "title": "A"},
                            {"url": "https://e.com/b"},
                        ],
                    },
                }
            ],
        )
        assert out["calls"][0]["url"] == "https://api.firecrawl.dev/v2/map"
        assert out["result"] == {"success": True, "links": ["https://e.com/a", "https://e.com/b"]}


# ---------------------------------------------------------------------------
# exa - /findSimilar deprecated; useAutoprompt ignored
# ---------------------------------------------------------------------------

EXA_ENV = {"TOOL_EXA_API_KEY": "exa-key"}


class TestExa:
    def test_search_no_longer_sends_use_autoprompt(self):
        out = call(
            "exa",
            "search",
            ["rust async", "3", "auto", "true"],
            env=EXA_ENV,
            responses=[{"status": 200, "body": {"results": [{"id": "1", "url": "u"}]}}],
        )
        assert out["ok"], out["error"]
        c = out["calls"][0]
        assert c["url"] == "https://api.exa.ai/search"
        assert c["headers"]["x-api-key"] == "exa-key"
        assert c["json"] == {"query": "rust async", "numResults": 3, "type": "auto"}
        assert out["result"]["autopromptString"] is None

    def test_find_similar_uses_contents_then_search(self):
        out = call(
            "exa",
            "find_similar",
            ["https://blog.example.com/post", "2"],
            env=EXA_ENV,
            responses=[
                {
                    "status": 200,
                    "body": {
                        "results": [
                            {
                                "url": "https://blog.example.com/post",
                                "title": "Tokio internals",
                                "text": "How the  scheduler\nworks",
                            }
                        ]
                    },
                },
                {
                    "status": 200,
                    "body": {
                        "results": [
                            {"id": "s", "url": "https://blog.example.com/post/", "title": "self"},
                            {"id": "a", "url": "https://a.com", "title": "A"},
                            {"id": "b", "url": "https://b.com", "title": "B"},
                        ]
                    },
                },
            ],
        )
        assert out["ok"], out["error"]
        urls = [c["url"] for c in out["calls"]]
        assert urls == ["https://api.exa.ai/contents", "https://api.exa.ai/search"]
        assert "/findSimilar" not in " ".join(urls)
        assert out["calls"][0]["json"] == {
            "urls": ["https://blog.example.com/post"],
            "text": {"maxCharacters": 400},
        }
        assert out["calls"][1]["json"] == {
            "query": "Tokio internals - How the scheduler works",
            "numResults": 3,
            "type": "auto",
        }
        assert [r["id"] for r in out["result"]["results"]] == ["a", "b"]

    def test_find_similar_unreadable_source_is_an_error(self):
        out = call(
            "exa",
            "find_similar",
            ["https://x.invalid"],
            env=EXA_ENV,
            responses=[
                {
                    "status": 200,
                    "body": {
                        "results": [],
                        "statuses": [
                            {"id": "x", "status": "error", "error": {"tag": "CRAWL_NOT_FOUND"}}
                        ],
                    },
                }
            ],
        )
        assert not out["ok"]
        assert "CRAWL_NOT_FOUND" in out["error"]
        assert len(out["calls"]) == 1


# ---------------------------------------------------------------------------
# tavily - key goes in Authorization: Bearer, not the JSON body
# ---------------------------------------------------------------------------


class TestTavily:
    def test_search_sends_bearer_and_no_key_in_body(self):
        out = call(
            "tavily",
            "search",
            ["sandbox security", json.dumps({"max_results": 3, "topic": "news"})],
            env={"TOOL_TAVILY_API_KEY": "tvly-abc"},
            responses=[{"status": 200, "body": {"results": [], "query": "sandbox security"}}],
        )
        assert out["ok"], out["error"]
        c = out["calls"][0]
        assert c["url"] == "https://api.tavily.com/search"
        assert c["headers"]["authorization"] == "Bearer tvly-abc"
        assert c["json"] == {"query": "sandbox security", "max_results": 3, "topic": "news"}
        assert "api_key" not in c["body"]

    def test_extract_sends_bearer_and_no_key_in_body(self):
        out = call(
            "tavily",
            "extract",
            [["https://e.com"]],
            env={"TOOL_TAVILY_API_KEY": "tvly-abc"},
            responses=[{"status": 200, "body": {"results": [], "failed_results": []}}],
        )
        c = out["calls"][0]
        assert c["url"] == "https://api.tavily.com/extract"
        assert c["headers"]["authorization"] == "Bearer tvly-abc"
        assert "api_key" not in c["json"]


# ---------------------------------------------------------------------------
# aws-s3 - ListObjectsV2 parsing, SigV4 UriEncode (unverified in triage)
# ---------------------------------------------------------------------------

S3_ENV = {
    "TOOL_AWS_ACCESS_KEY_ID": "AKIDEXAMPLE",
    "TOOL_AWS_SECRET_ACCESS_KEY": "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY",
    "TOOL_AWS_REGION": "eu-central-1",
    "TOOL_AWS_S3_BUCKET": "bkt",
}

_LIST_XML = """<?xml version="1.0" encoding="UTF-8"?>
<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">
  <Name>bkt</Name><Prefix></Prefix><KeyCount>3</KeyCount><MaxKeys>1000</MaxKeys>
  <IsTruncated>true</IsTruncated>
  <Contents><Key>a.txt</Key><LastModified>2026-01-01T00:00:00.000Z</LastModified>
    <ETag>"e1"</ETag><Size>11</Size><StorageClass>STANDARD</StorageClass></Contents>
  <Contents><Key>b &amp; c.txt</Key><LastModified>2026-02-02T00:00:00.000Z</LastModified>
    <ETag>"e2"</ETag><Size>22</Size><StorageClass>STANDARD</StorageClass></Contents>
  <Contents><Key>d.txt</Key><LastModified>2026-03-03T00:00:00.000Z</LastModified>
    <ETag>"e3"</ETag><Size>33</Size><StorageClass>STANDARD</StorageClass></Contents>
  <NextContinuationToken>1ueGcxLPRx1Tr/XYExHnhbYLgveDs2J/wm36Hy4vbOwM=</NextContinuationToken>
</ListBucketResult>"""


def _sigv4_check(call_rec, secret, region):
    """Recompute the SigV4 signature in Python from what was sent."""
    import hashlib
    import hmac
    from urllib.parse import urlsplit

    h = call_rec["headers"]
    auth = h["authorization"]
    assert auth.startswith("AWS4-HMAC-SHA256 ")
    fields = dict(p.strip().split("=", 1) for p in auth[len("AWS4-HMAC-SHA256 ") :].split(","))
    signed = fields["SignedHeaders"].split(";")
    url = urlsplit(call_rec["url"])
    canonical_headers = "".join(f"{k}:{h[k]}\n" for k in signed)
    canonical = "\n".join(
        [
            call_rec["method"],
            url.path,
            url.query,
            canonical_headers,
            ";".join(signed),
            h["x-amz-content-sha256"],
        ]
    )
    date = h["x-amz-date"]
    scope = f"{date[:8]}/{region}/s3/aws4_request"
    sts = "\n".join(
        ["AWS4-HMAC-SHA256", date, scope, hashlib.sha256(canonical.encode()).hexdigest()]
    )

    def _h(k, m):
        return hmac.new(k, m.encode(), hashlib.sha256).digest()

    k = _h(("AWS4" + secret).encode(), date[:8])
    for part in (region, "s3", "aws4_request"):
        k = _h(k, part)
    expected = hmac.new(k, sts.encode(), hashlib.sha256).hexdigest()
    assert fields["Signature"] == expected
    assert signed == sorted(signed)


class TestAwsS3:
    def test_list_objects_reads_every_object(self):
        out = call(
            "aws-s3",
            "list_objects",
            ["", "1000"],
            env=S3_ENV,
            responses=[{"status": 200, "body": _LIST_XML}],
        )
        assert out["ok"], out["error"]
        assert out["result"]["objects"] == [
            {"key": "a.txt", "size": 11, "lastModified": "2026-01-01T00:00:00.000Z"},
            {"key": "b & c.txt", "size": 22, "lastModified": "2026-02-02T00:00:00.000Z"},
            {"key": "d.txt", "size": 33, "lastModified": "2026-03-03T00:00:00.000Z"},
        ]
        assert out["result"]["count"] == 3
        assert out["result"]["isTruncated"] is True
        assert out["result"]["nextContinuationToken"].startswith("1ueGcxLPRx1Tr/")
        c = out["calls"][0]
        assert c["url"] == "https://bkt.s3.eu-central-1.amazonaws.com/?list-type=2&max-keys=1000"
        _sigv4_check(c, S3_ENV["TOOL_AWS_SECRET_ACCESS_KEY"], "eu-central-1")

    def test_continuation_token_is_sorted_first_and_encoded(self):
        out = call(
            "aws-s3",
            "list_objects",
            ["logs/", "10", "a/b+c="],
            env=S3_ENV,
            responses=[{"status": 200, "body": "<ListBucketResult></ListBucketResult>"}],
        )
        c = out["calls"][0]
        assert c["url"] == (
            "https://bkt.s3.eu-central-1.amazonaws.com/"
            "?continuation-token=a%2Fb%2Bc%3D&list-type=2&max-keys=10&prefix=logs%2F"
        )
        _sigv4_check(c, S3_ENV["TOOL_AWS_SECRET_ACCESS_KEY"], "eu-central-1")

    def test_key_with_reserved_characters_is_uri_encoded_and_signed(self):
        out = call(
            "aws-s3",
            "put_object",
            ["reports/Q1 (final)!*.txt", "hello", "text/plain"],
            env=S3_ENV,
            responses=[{"status": 200, "body": ""}],
        )
        assert out["ok"], out["error"]
        c = out["calls"][0]
        assert c["url"] == (
            "https://bkt.s3.eu-central-1.amazonaws.com/reports/Q1%20%28final%29%21%2A.txt"
        )
        assert c["method"] == "PUT"
        _sigv4_check(c, S3_ENV["TOOL_AWS_SECRET_ACCESS_KEY"], "eu-central-1")


# ---------------------------------------------------------------------------
# gdrive - export formats per Google type, shared drives (unverified in triage)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def gdrive_env():
    from tests.test_connectors_048 import _rsa_key_pem

    sa = {"client_email": "bot@proj.iam.gserviceaccount.com", "private_key": _rsa_key_pem()}
    return {"TOOL_GOOGLE_SERVICE_ACCOUNT": json.dumps(sa)}


_TOKEN = {"status": 200, "body": {"access_token": "ya29.x"}}


class TestGdrive:
    def test_sheet_is_exported_as_csv_not_text_plain(self, gdrive_env):
        out = call(
            "gdrive",
            "read_file",
            ["sheet1"],
            env=gdrive_env,
            responses=[
                _TOKEN,
                _TOKEN,
                {
                    "status": 200,
                    "body": {
                        "id": "sheet1",
                        "name": "Budget",
                        "mimeType": "application/vnd.google-apps.spreadsheet",
                    },
                },
                {"status": 200, "body": "a,b\n1,2\n"},
            ],
        )
        assert out["ok"], out["error"]
        # read_file fetches a token itself and api() fetches another.
        urls = [c["url"] for c in out["calls"] if "oauth2" not in c["url"]]
        assert out["calls"][0]["url"] == "https://oauth2.googleapis.com/token"
        assert urls[0] == (
            "https://www.googleapis.com/drive/v3/files/sheet1"
            "?fields=id,name,mimeType&supportsAllDrives=true"
        )
        assert urls[1] == (
            "https://www.googleapis.com/drive/v3/files/sheet1/export?mimeType=text%2Fcsv"
        )
        assert out["calls"][3]["headers"]["authorization"] == "Bearer ya29.x"
        assert out["result"] == {"id": "sheet1", "name": "Budget", "content": "a,b\n1,2\n"}

    def test_doc_is_still_exported_as_text(self, gdrive_env):
        out = call(
            "gdrive",
            "read_file",
            ["d1"],
            env=gdrive_env,
            responses=[
                _TOKEN,
                _TOKEN,
                {
                    "status": 200,
                    "body": {"name": "D", "mimeType": "application/vnd.google-apps.document"},
                },
                {"status": 200, "body": "hello"},
            ],
        )
        assert out["calls"][3]["url"].endswith("/files/d1/export?mimeType=text%2Fplain")

    def test_export_error_is_raised_not_returned_as_content(self, gdrive_env):
        out = call(
            "gdrive",
            "read_file",
            ["d1"],
            env=gdrive_env,
            responses=[
                _TOKEN,
                _TOKEN,
                {
                    "status": 200,
                    "body": {"name": "D", "mimeType": "application/vnd.google-apps.document"},
                },
                {"status": 403, "body": {"error": {"message": "exportSizeLimitExceeded"}}},
            ],
        )
        assert not out["ok"]
        assert "403" in out["error"]

    def test_unexportable_type_fails_clearly(self, gdrive_env):
        out = call(
            "gdrive",
            "read_file",
            ["f1"],
            env=gdrive_env,
            responses=[
                _TOKEN,
                _TOKEN,
                {
                    "status": 200,
                    "body": {"name": "F", "mimeType": "application/vnd.google-apps.form"},
                },
            ],
        )
        assert not out["ok"]
        assert "cannot be exported" in out["error"]
        assert len(out["calls"]) == 3  # two token fetches + metadata, no export

    def test_list_includes_shared_drives_and_caps_page_size(self, gdrive_env):
        out = call(
            "gdrive",
            "list_files",
            ["", 5000],
            env=gdrive_env,
            responses=[_TOKEN, {"status": 200, "body": {"files": []}}],
        )
        assert out["calls"][1]["url"] == (
            "https://www.googleapis.com/drive/v3/files?q=trashed%20%3D%20false&pageSize=1000"
            "&supportsAllDrives=true&includeItemsFromAllDrives=true"
            "&fields=files(id,name,mimeType,modifiedTime,size)"
        )


# ---------------------------------------------------------------------------
# sendgrid - GET /marketing/contacts is a 50-contact sample (unverified in triage)
# ---------------------------------------------------------------------------

SG_ENV = {"TOOL_SENDGRID_API_KEY": "SG.x"}


class TestSendgridContacts:
    def test_list_without_query_drops_the_nonexistent_page_size(self):
        contacts = [{"id": str(i), "email": f"u{i}@e.com"} for i in range(50)]
        out = call(
            "sendgrid",
            "list_contacts",
            ["", 10],
            env=SG_ENV,
            responses=[{"status": 200, "body": {"result": contacts, "contact_count": 50}}],
        )
        assert out["ok"], out["error"]
        c = out["calls"][0]
        assert c["url"] == "https://api.sendgrid.com/v3/marketing/contacts"
        assert c["headers"]["authorization"] == "Bearer SG.x"
        assert len(out["result"]) == 10

    def test_search_lowercases_the_email_term(self):
        out = call(
            "sendgrid",
            "list_contacts",
            ["Ann@Acme.COM"],
            env=SG_ENV,
            responses=[{"status": 200, "body": {"result": [], "contact_count": 0}}],
        )
        c = out["calls"][0]
        assert c["url"] == "https://api.sendgrid.com/v3/marketing/contacts/search"
        assert c["json"] == {
            "query": "email LIKE '%ann@acme.com%' OR first_name LIKE '%Ann@Acme.COM%' "
            "OR last_name LIKE '%Ann@Acme.COM%'"
        }

    def test_search_still_escapes_quotes(self):
        out = call(
            "sendgrid",
            "list_contacts",
            ["O'Neil"],
            env=SG_ENV,
            responses=[{"status": 200, "body": {"result": []}}],
        )
        assert "o\\'neil" in out["calls"][0]["json"]["query"]
        assert "O\\'Neil" in out["calls"][0]["json"]["query"]


# ---------------------------------------------------------------------------
# cloudflare-workers - KV keys must be percent-encoded (unverified in triage)
# ---------------------------------------------------------------------------

CF_ENV = {"TOOL_CLOUDFLARE_API_TOKEN": "cf-tok", "TOOL_CLOUDFLARE_ACCOUNT_ID": "acc1"}


class TestCloudflareKv:
    def test_kv_put_encodes_key_and_sends_octet_stream(self):
        out = call(
            "cloudflare-workers",
            "kv_put",
            ["ns1", "users/42?x#y", "v"],
            env=CF_ENV,
            responses=[{"status": 200, "body": {"success": True}}],
        )
        assert out["ok"], out["error"]
        c = out["calls"][0]
        assert c["url"] == (
            "https://api.cloudflare.com/client/v4/accounts/acc1/storage/kv/namespaces/ns1"
            "/values/users%2F42%3Fx%23y"
        )
        assert c["method"] == "PUT"
        assert c["headers"]["authorization"] == "Bearer cf-tok"
        assert c["headers"]["content-type"] == "application/octet-stream"
        assert c["body"] == "v"

    def test_kv_get_encodes_key(self):
        out = call(
            "cloudflare-workers",
            "kv_get",
            ["ns1", "a b"],
            env=CF_ENV,
            responses=[{"status": 200, "body": "val"}],
        )
        assert out["calls"][0]["url"].endswith("/values/a%20b")
        assert out["result"] == {"key": "a b", "value": "val"}

    def test_list_namespaces_requests_largest_page(self):
        out = call(
            "cloudflare-workers",
            "list_kv_namespaces",
            [],
            env=CF_ENV,
            responses=[
                {"status": 200, "body": {"success": True, "result": [{"id": "n", "title": "t"}]}}
            ],
        )
        assert out["calls"][0]["url"] == (
            "https://api.cloudflare.com/client/v4/accounts/acc1/storage/kv/namespaces?per_page=1000"
        )
        assert out["result"] == [{"id": "n", "title": "t"}]


# ---------------------------------------------------------------------------
# qdrant - /points/search deprecated for the Query API (unverified in triage)
# ---------------------------------------------------------------------------


class TestQdrant:
    def test_search_uses_query_api(self):
        out = call(
            "qdrant",
            "search",
            ["docs", [0.1, 0.2], "3", {"must": [{"key": "lang", "match": {"value": "cs"}}]}],
            env={"TOOL_QDRANT_URL": "https://q.example.com/", "TOOL_QDRANT_API_KEY": "qk"},
            responses=[
                {
                    "status": 200,
                    "body": {
                        "result": {"points": [{"id": 7, "score": 0.8, "payload": {"t": "x"}}]},
                        "status": "ok",
                    },
                }
            ],
        )
        assert out["ok"], out["error"]
        c = out["calls"][0]
        assert c["url"] == "https://q.example.com/collections/docs/points/query"
        assert c["method"] == "POST"
        assert c["headers"]["api-key"] == "qk"
        assert c["json"] == {
            "query": [0.1, 0.2],
            "limit": 3,
            "with_payload": True,
            "filter": {"must": [{"key": "lang", "match": {"value": "cs"}}]},
        }
        assert out["result"]["results"] == [{"id": 7, "score": 0.8, "payload": {"t": "x"}}]


# ---------------------------------------------------------------------------
# sap - APIKey is the API Hub sandbox convention; tenants use Basic + CSRF
# ---------------------------------------------------------------------------

SAP_TENANT_ENV = {
    "TOOL_SAP_BASE_URL": "https://my1-api.s4hana.cloud.sap/",
    "TOOL_SAP_USERNAME": "COMM_USER",
    "TOOL_SAP_PASSWORD": "pw",
}
_SAP_BASIC = "Basic " + base64.b64encode(b"COMM_USER:pw").decode()


class TestSap:
    def test_tenant_read_uses_basic_auth_and_escaped_filter(self):
        out = call(
            "sap",
            "get_business_partners",
            ["O'Brien & Co", 5],
            env=SAP_TENANT_ENV,
            responses=[{"status": 200, "body": {"d": {"results": []}}}],
        )
        assert out["ok"], out["error"]
        c = out["calls"][0]
        assert c["url"] == (
            "https://my1-api.s4hana.cloud.sap/sap/opu/odata/sap/API_BUSINESS_PARTNER/"
            "A_BusinessPartner?$top=5&$format=json&$filter="
            "substringof('O''Brien%20%26%20Co'%2CBusinessPartnerFullName)"
        )
        assert c["headers"]["authorization"] == _SAP_BASIC
        assert "apikey" not in c["headers"]

    def test_write_fetches_csrf_token_and_replays_it_with_cookies(self):
        out = call(
            "sap",
            "create_sales_order",
            ["1000123", [{"material": "TG11", "quantity": 2}]],
            env=SAP_TENANT_ENV,
            responses=[
                {
                    "status": 200,
                    "body": {"d": {"EntitySets": []}},
                    "headers": {"x-csrf-token": "tok==", "set-cookie": "SAP_SESSIONID=abc; path=/"},
                },
                {"status": 201, "body": {"d": {"SalesOrder": "42", "SoldToParty": "1000123"}}},
            ],
        )
        assert out["ok"], out["error"]
        fetch_call, post = out["calls"]
        assert fetch_call["url"] == (
            "https://my1-api.s4hana.cloud.sap/sap/opu/odata/sap/API_SALES_ORDER_SRV/"
        )
        assert fetch_call["method"] == "GET"
        assert fetch_call["headers"]["x-csrf-token"] == "Fetch"
        assert fetch_call["headers"]["authorization"] == _SAP_BASIC
        assert post["url"] == (
            "https://my1-api.s4hana.cloud.sap/sap/opu/odata/sap/API_SALES_ORDER_SRV/A_SalesOrder"
        )
        assert post["method"] == "POST"
        assert post["headers"]["x-csrf-token"] == "tok=="
        assert post["headers"]["cookie"] == "SAP_SESSIONID=abc"
        assert post["json"]["SoldToParty"] == "1000123"
        assert out["result"] == {"id": "42", "customer": "1000123"}

    def test_sandbox_api_key_path_still_works(self):
        out = call(
            "sap",
            "get_material",
            ["TG11"],
            env={
                "TOOL_SAP_BASE_URL": "https://sandbox.api.sap.com/s4hanacloud",
                "TOOL_SAP_API_KEY": "k",
            },
            responses=[{"status": 200, "body": {"d": {"Product": "TG11"}}}],
        )
        c = out["calls"][0]
        assert c["url"] == (
            "https://sandbox.api.sap.com/s4hanacloud/sap/opu/odata/sap/API_PRODUCT_SRV/"
            "A_Product('TG11')?$format=json"
        )
        assert c["headers"]["apikey"] == "k"
        assert "authorization" not in c["headers"]

    def test_unconfigured_fails_before_network(self):
        out = call("sap", "get_material", ["X"], env={"TOOL_SAP_BASE_URL": "https://x"})
        assert not out["ok"]
        assert "not configured" in out["error"]
        assert out["calls"] == []


# ---------------------------------------------------------------------------
# servicenow - sysparm_query was not URL-encoded (unverified in triage)
# ---------------------------------------------------------------------------

SN_ENV = {
    "TOOL_SERVICENOW_INSTANCE": "acme",
    "TOOL_SERVICENOW_USERNAME": "u",
    "TOOL_SERVICENOW_PASSWORD": "p",
}


class TestServiceNow:
    def test_incident_query_is_url_encoded(self):
        out = call(
            "servicenow",
            "get_incidents",
            ["disk & #1", "2", 5],
            env=SN_ENV,
            responses=[
                {
                    "status": 200,
                    "body": {"result": [{"sys_id": "s", "sys_created_on": "2026-12-01 10:00:00"}]},
                }
            ],
        )
        assert out["ok"], out["error"]
        c = out["calls"][0]
        assert c["url"].endswith(
            "/api/now/table/incident?sysparm_limit=5&sysparm_display_value=true"
            "&sysparm_query=short_descriptionLIKEdisk%20%26%20%231%5Estate%3D2"
        )
        assert c["headers"]["authorization"] == "Basic " + base64.b64encode(b"u:p").decode()
        assert out["result"][0]["created_on"] == "2026-12-01 10:00:00"

    def test_change_request_state_query_is_url_encoded(self):
        out = call(
            "servicenow",
            "get_change_requests",
            ["-1"],
            env=SN_ENV,
            responses=[{"status": 200, "body": {"result": []}}],
        )
        assert out["calls"][0]["url"].endswith("&sysparm_query=state%3D-1")


def test_gdrive_signs_in_process_without_a_key_file():
    """The service-account key must never be written to disk or passed to a shell."""
    from pathlib import Path

    src = (
        Path(__file__).resolve().parents[1]
        / "src/sandcastle/engine/tools/connectors/gdrive.mjs"
    ).read_text()
    assert "child_process" not in src and "_sa_key" not in src and "openssl" not in src
    assert 'createSign("RSA-SHA256")' in src
