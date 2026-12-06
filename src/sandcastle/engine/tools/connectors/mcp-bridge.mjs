/**
 * MCP Bridge connector - call any Model Context Protocol server from workflows.
 * Dual-mode: importable functions + CLI dispatch.
 *
 * Transport: Streamable HTTP, dual-era client.
 *
 *  - Modern (protocol 2026-07-28, stateless): no handshake. Every request is
 *    a POST carrying `_meta` (protocolVersion, clientInfo, clientCapabilities)
 *    and the mirrored headers MCP-Protocol-Version, Mcp-Method, Mcp-Name, plus
 *    Mcp-Param-* for tool parameters annotated with `x-mcp-header`.
 *  - Legacy (protocol 2025-11-25 and earlier): `initialize`, then
 *    `notifications/initialized`, then requests carrying MCP-Session-Id (when
 *    the server assigned one) and MCP-Protocol-Version.
 *
 * The bridge tries modern first and falls back to legacy only when a 4xx body
 * is not a recognised modern JSON-RPC error, as the spec prescribes:
 * https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http#backward-compatibility
 *
 * Replies may be a JSON object or a request-scoped SSE stream; both are read.
 *
 * Credentials:
 *   TOOL_MCP_SERVER_URL    (required) the MCP endpoint, e.g. https://host/mcp
 *   TOOL_MCP_BEARER_TOKEN  (optional) sent as `Authorization: Bearer <token>`
 */

const SERVER_URL = process.env.TOOL_MCP_SERVER_URL || "";
const BEARER_TOKEN = process.env.TOOL_MCP_BEARER_TOKEN || "";

export const MODERN_PROTOCOL_VERSION = "2026-07-28";
export const LEGACY_PROTOCOL_VERSION = "2025-11-25";
// Versions this client can speak, newest first. Anything not in the modern
// set is spoken through the initialize handshake.
const MODERN_VERSIONS = [MODERN_PROTOCOL_VERSION];
const LEGACY_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"];

const CLIENT_INFO = { name: "sandcastle-mcp-bridge", version: "2.0.0" };
const TIMEOUT_MS = 30000;
const MAX_PAGES = 50;

// JSON-RPC codes that identify a modern (2026-07-28+) server.
const HEADER_MISMATCH = -32020;
const MISSING_CLIENT_CAPABILITY = -32021;
const UNSUPPORTED_PROTOCOL_VERSION = -32022;
const MODERN_ERROR_CODES = new Set([
  HEADER_MISMATCH,
  MISSING_CLIENT_CAPABILITY,
  UNSUPPORTED_PROTOCOL_VERSION,
]);

// Per-process connection state. The era is a property of the server, so it is
// cached once determined (spec: "Clients SHOULD cache the result").
const state = {
  era: null, // "modern" | "legacy" | null (unknown)
  version: MODERN_PROTOCOL_VERSION,
  sessionId: null,
  initialized: false,
  toolSchemas: null, // Map name -> inputSchema, filled by tools/list
};

let _requestId = 0;
function nextId() {
  return ++_requestId;
}

class McpHttpError extends Error {
  constructor(status, rpcError, text) {
    const detail = rpcError
      ? `MCP error ${rpcError.code}: ${rpcError.message}`
      : `MCP server ${status}: ${String(text || "").slice(0, 500)}`;
    super(status && rpcError ? `${detail} (HTTP ${status})` : detail);
    this.status = status;
    this.rpcError = rpcError || null;
  }
}

// ---------------------------------------------------------------------------
// Header encoding (spec "Value Encoding")
// ---------------------------------------------------------------------------

/** Encode a header value, using the =?base64?...?= sentinel when unsafe. */
export function encodeHeaderValue(value) {
  let s;
  if (typeof value === "boolean") s = value ? "true" : "false";
  else if (typeof value === "number") s = String(Math.trunc(value));
  else s = String(value);
  const plainSafe =
    /^[\x20-\x7E\t]*$/.test(s) &&
    s === s.trim() &&
    !(s.startsWith("=?base64?") && s.endsWith("?="));
  if (plainSafe) return s;
  return `=?base64?${Buffer.from(s, "utf8").toString("base64")}?=`;
}

const TCHAR = /^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$/;

/**
 * Collect `x-mcp-header` annotations from an inputSchema.
 * Returns {ok: true, params: [{name, path}]} or {ok: false, reason}.
 * Annotations are only valid on primitive (string/integer/boolean) properties
 * reachable through a chain of `properties` keys.
 */
export function collectHeaderParams(schema) {
  const params = [];
  const seen = new Set();
  let reason = null;

  function walkValid(node, path) {
    if (!node || typeof node !== "object") return;
    if (Object.prototype.hasOwnProperty.call(node, "x-mcp-header")) {
      const name = node["x-mcp-header"];
      const type = node.type;
      if (typeof name !== "string" || !name || !TCHAR.test(name)) {
        reason = reason || `invalid x-mcp-header value ${JSON.stringify(name)}`;
      } else if (!["string", "integer", "boolean"].includes(type)) {
        reason = reason || `x-mcp-header '${name}' on a non-primitive (${type}) property`;
      } else if (seen.has(name.toLowerCase())) {
        reason = reason || `duplicate x-mcp-header '${name}'`;
      } else {
        seen.add(name.toLowerCase());
        params.push({ name, path });
      }
    }
    const props = node.properties;
    if (props && typeof props === "object") {
      for (const [key, child] of Object.entries(props)) walkValid(child, [...path, key]);
    }
    // Anything reachable other than through `properties` must not be annotated.
    for (const [key, child] of Object.entries(node)) {
      if (key === "properties" || key === "x-mcp-header") continue;
      if (child && typeof child === "object") walkForbidden(child);
    }
  }

  function walkForbidden(node) {
    if (Array.isArray(node)) {
      node.forEach(walkForbidden);
      return;
    }
    if (!node || typeof node !== "object") return;
    if (Object.prototype.hasOwnProperty.call(node, "x-mcp-header")) {
      reason = reason || "x-mcp-header on a property not statically reachable via `properties`";
    }
    for (const child of Object.values(node)) {
      if (child && typeof child === "object") walkForbidden(child);
    }
  }

  walkValid(schema, []);
  return reason ? { ok: false, reason } : { ok: true, params };
}

function headerParamsFor(schema, args) {
  const headers = {};
  if (!schema) return headers;
  const found = collectHeaderParams(schema);
  if (!found.ok) return headers;
  for (const { name, path } of found.params) {
    let v = args;
    for (const key of path) v = v == null ? undefined : v[key];
    if (v === undefined || v === null) continue;
    headers[`Mcp-Param-${name}`] = encodeHeaderValue(v);
  }
  return headers;
}

// ---------------------------------------------------------------------------
// Transport
// ---------------------------------------------------------------------------

function baseHeaders() {
  const h = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
  };
  if (BEARER_TOKEN) h["Authorization"] = `Bearer ${BEARER_TOKEN}`;
  return h;
}

/** Parse one SSE event block into its `data` payload (or null). */
function sseEventData(block) {
  const data = [];
  for (const rawLine of block.split(/\r\n|\r|\n/)) {
    if (!rawLine || rawLine.startsWith(":")) continue; // comment / keep-alive
    const idx = rawLine.indexOf(":");
    const field = idx === -1 ? rawLine : rawLine.slice(0, idx);
    let value = idx === -1 ? "" : rawLine.slice(idx + 1);
    if (value.startsWith(" ")) value = value.slice(1);
    if (field === "data") data.push(value);
  }
  return data.length ? data.join("\n") : null;
}

/**
 * Read an SSE response until the JSON-RPC response with `id` arrives.
 * `onMessage` sees every other message (notifications, legacy server
 * requests). Returns the matching response message.
 */
async function readSse(resp, id, onMessage) {
  const handle = async (block) => {
    const payload = sseEventData(block);
    if (payload == null || payload === "") return null;
    let msg;
    try {
      msg = JSON.parse(payload);
    } catch {
      return null; // not JSON-RPC; ignore
    }
    if (msg && msg.id === id && ("result" in msg || "error" in msg)) return msg;
    await onMessage(msg);
    return null;
  };

  if (!resp.body || typeof resp.body.getReader !== "function") {
    const text = await resp.text();
    for (const block of text.split(/\r\n\r\n|\n\n|\r\r/)) {
      const m = await handle(block);
      if (m) return m;
    }
    return null;
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (value) buf += decoder.decode(value, { stream: true });
      if (done) buf += decoder.decode();
      let match;
      while ((match = /\r\n\r\n|\n\n|\r\r/.exec(buf))) {
        const block = buf.slice(0, match.index);
        buf = buf.slice(match.index + match[0].length);
        const m = await handle(block);
        if (m) return m;
      }
      if (done) {
        if (buf.trim()) {
          const m = await handle(buf);
          if (m) return m;
        }
        return null;
      }
    }
  } finally {
    // Closing the stream once the response is in is harmless; before it, it
    // is the modern cancellation signal - either way we are done reading.
    try {
      await reader.cancel();
    } catch {
      /* already closed */
    }
  }
}

async function post(message, extraHeaders = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), TIMEOUT_MS);
  try {
    return await fetch(SERVER_URL, {
      method: "POST",
      headers: { ...baseHeaders(), ...extraHeaders },
      body: JSON.stringify(message),
      signal: controller.signal,
    });
  } catch (err) {
    if (err.name === "AbortError") {
      throw new Error(`MCP server timeout after ${TIMEOUT_MS / 1000}s: ${SERVER_URL}`);
    }
    throw err;
  } finally {
    clearTimeout(timer);
  }
}

function tryParseJson(text) {
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}

/**
 * POST one JSON-RPC request and return its response message.
 * Throws McpHttpError for HTTP or JSON-RPC errors.
 */
async function exchange(message, extraHeaders, onMessage) {
  const resp = await post(message, extraHeaders);
  const ctype = (resp.headers.get("content-type") || "").toLowerCase();
  const sid = resp.headers.get("mcp-session-id");

  if (!resp.ok) {
    const text = await resp.text();
    const body = tryParseJson(text);
    throw new McpHttpError(resp.status, body && body.error ? body.error : null, text);
  }

  let msg;
  if (ctype.includes("text/event-stream")) {
    msg = await readSse(resp, message.id, onMessage);
    if (!msg) {
      throw new Error(`MCP server closed the SSE stream without a response to request ${message.id}`);
    }
  } else {
    const text = await resp.text();
    msg = tryParseJson(text);
    if (!msg || typeof msg !== "object") {
      throw new Error(`MCP server returned a non-JSON body (${ctype || "no content-type"}): ${text.slice(0, 200)}`);
    }
  }
  if (msg.error) throw new McpHttpError(resp.status, msg.error, "");
  return { result: msg.result, sessionId: sid };
}

function isModernError(err) {
  if (!(err instanceof McpHttpError) || !err.rpcError) return false;
  if (MODERN_ERROR_CODES.has(err.rpcError.code)) return true;
  // A modern server answers an unimplemented method with 404 + -32601; a
  // legacy HTTP+SSE server's 404 has no JSON-RPC body.
  return err.status === 404 && err.rpcError.code === -32601;
}

function supportedFrom(err) {
  const s = err.rpcError?.data?.supported;
  return Array.isArray(s) ? s.map(String) : [];
}

// ---------------------------------------------------------------------------
// Modern (stateless) path
// ---------------------------------------------------------------------------

function nameFor(method, params) {
  if (method === "tools/call" || method === "prompts/get") return params?.name;
  if (method === "resources/read") return params?.uri;
  return undefined;
}

async function modernRequest(method, params, extraHeaders) {
  const id = nextId();
  const fullParams = {
    ...params,
    _meta: {
      ...(params?._meta || {}),
      "io.modelcontextprotocol/protocolVersion": state.version,
      "io.modelcontextprotocol/clientInfo": CLIENT_INFO,
      "io.modelcontextprotocol/clientCapabilities": {},
    },
  };
  const headers = {
    "MCP-Protocol-Version": state.version,
    "Mcp-Method": method,
    ...extraHeaders,
  };
  const name = nameFor(method, params);
  if (name !== undefined && name !== null) headers["Mcp-Name"] = encodeHeaderValue(name);
  const { result } = await exchange(
    { jsonrpc: "2.0", id, method, params: fullParams },
    headers,
    async () => {},
  );
  return result;
}

// ---------------------------------------------------------------------------
// Legacy (initialize + session) path
// ---------------------------------------------------------------------------

function legacyHeaders() {
  const h = {};
  if (state.initialized) h["MCP-Protocol-Version"] = state.version;
  if (state.sessionId) h["MCP-Session-Id"] = state.sessionId;
  return h;
}

/** Legacy servers may send their own requests on an SSE stream; decline them. */
async function declineServerRequest(msg) {
  if (!msg || msg.id === undefined || !msg.method) return; // notification
  try {
    const resp = await post(
      {
        jsonrpc: "2.0",
        id: msg.id,
        error: { code: -32601, message: `sandcastle-mcp-bridge does not support ${msg.method}` },
      },
      legacyHeaders(),
    );
    await resp.text();
  } catch {
    /* best effort */
  }
}

async function legacyInitialize() {
  state.sessionId = null;
  state.initialized = false;
  const id = nextId();
  const { result, sessionId } = await exchange(
    {
      jsonrpc: "2.0",
      id,
      method: "initialize",
      params: {
        protocolVersion: LEGACY_PROTOCOL_VERSION,
        capabilities: {},
        clientInfo: CLIENT_INFO,
      },
    },
    {},
    declineServerRequest,
  );
  const negotiated = result?.protocolVersion;
  if (negotiated && !LEGACY_VERSIONS.includes(negotiated)) {
    throw new Error(
      `MCP server negotiated unsupported protocol version ${negotiated}; ` +
        `this bridge speaks ${[...MODERN_VERSIONS, ...LEGACY_VERSIONS].join(", ")}`,
    );
  }
  state.version = negotiated || LEGACY_PROTOCOL_VERSION;
  state.sessionId = sessionId || null;
  state.initialized = true;

  const resp = await post({ jsonrpc: "2.0", method: "notifications/initialized" }, legacyHeaders());
  const text = await resp.text();
  if (!resp.ok) {
    const body = tryParseJson(text);
    throw new McpHttpError(resp.status, body && body.error ? body.error : null, text);
  }
}

async function legacyRequest(method, params, retried = false) {
  if (!state.initialized) await legacyInitialize();
  const id = nextId();
  const message = { jsonrpc: "2.0", id, method };
  if (params && Object.keys(params).length) message.params = params;
  try {
    const { result } = await exchange(message, legacyHeaders(), declineServerRequest);
    return result;
  } catch (err) {
    // Session expired: the spec requires a fresh initialize, then retry once.
    if (!retried && err instanceof McpHttpError && err.status === 404 && state.sessionId) {
      state.initialized = false;
      return legacyRequest(method, params, true);
    }
    throw err;
  }
}

/** End a legacy session (HTTP DELETE). 405 means the server does not allow it. */
export async function close() {
  if (state.era !== "legacy" || !state.sessionId) return;
  try {
    const resp = await fetch(SERVER_URL, {
      method: "DELETE",
      headers: { ...(BEARER_TOKEN ? { Authorization: `Bearer ${BEARER_TOKEN}` } : {}), ...legacyHeaders() },
    });
    await resp.text();
  } catch {
    /* best effort */
  }
  state.sessionId = null;
  state.initialized = false;
}

// ---------------------------------------------------------------------------
// Era-aware request
// ---------------------------------------------------------------------------

async function rpc(method, params = {}, extraHeaders = {}) {
  if (!SERVER_URL) {
    throw new Error("TOOL_MCP_SERVER_URL is not set");
  }
  if (state.era === "legacy") return legacyRequest(method, params);

  try {
    const result = await modernRequest(method, params, extraHeaders);
    state.era = "modern";
    return result;
  } catch (err) {
    if (!(err instanceof McpHttpError) || state.era === "modern") throw err;

    if (isModernError(err)) {
      if (err.rpcError.code !== UNSUPPORTED_PROTOCOL_VERSION) throw err;
      const supported = supportedFrom(err);
      const modern = MODERN_VERSIONS.find((v) => supported.includes(v) && v !== state.version);
      if (modern) {
        state.version = modern;
        state.era = "modern";
        return modernRequest(method, params, extraHeaders);
      }
      if (!supported.some((v) => LEGACY_VERSIONS.includes(v))) {
        throw new Error(
          `MCP server supports protocol versions ${supported.join(", ") || "(none listed)"}; ` +
            `this bridge speaks ${[...MODERN_VERSIONS, ...LEGACY_VERSIONS].join(", ")}`,
        );
      }
      // A dual-era server that only offers legacy versions: handshake.
    } else if (![400, 404, 405].includes(err.status)) {
      throw err;
    }

    state.era = "legacy";
    state.version = LEGACY_PROTOCOL_VERSION;
    try {
      return await legacyRequest(method, params);
    } catch (legacyErr) {
      if (legacyErr instanceof McpHttpError && [404, 405].includes(legacyErr.status) && !state.initialized) {
        throw new Error(
          `MCP server at ${SERVER_URL} rejected both the 2026-07-28 and the initialize-based ` +
            `Streamable HTTP requests (HTTP ${legacyErr.status}). If it only offers the deprecated ` +
            `2024-11-05 HTTP+SSE transport, it is not supported by this bridge.`,
        );
      }
      throw legacyErr;
    }
  }
}

/** Validate resultType per spec: absent means complete; anything else fails. */
function completeResult(result, method) {
  const r = result || {};
  const type = r.resultType;
  if (type === undefined || type === "complete") return r;
  if (type === "input_required") {
    const kinds = (Array.isArray(r.inputRequests) ? r.inputRequests : Object.values(r.inputRequests || {}))
      .map((q) => q?.method)
      .filter(Boolean);
    throw new Error(
      `MCP server needs client input to finish ${method}` +
        (kinds.length ? ` (${kinds.join(", ")})` : "") +
        "; sandcastle-mcp-bridge cannot answer input requests",
    );
  }
  throw new Error(`MCP server returned unrecognised resultType '${type}' for ${method}`);
}

async function listAll(method, key) {
  const items = [];
  let cursor;
  for (let page = 0; page < MAX_PAGES; page++) {
    const params = cursor ? { cursor } : {};
    const result = completeResult(await rpc(method, params), method);
    items.push(...(result[key] || []));
    cursor = result.nextCursor;
    if (!cursor) break;
  }
  return items;
}

async function loadToolSchemas() {
  const tools = await listAll("tools/list", "tools");
  const valid = [];
  state.toolSchemas = new Map();
  for (const t of tools) {
    const check = collectHeaderParams(t.inputSchema || {});
    if (!check.ok) {
      // Spec: clients MUST exclude tools with invalid x-mcp-header annotations.
      console.error(`mcp-bridge: excluding tool '${t.name}': ${check.reason}`);
      continue;
    }
    state.toolSchemas.set(t.name, t.inputSchema || {});
    valid.push(t);
  }
  return valid;
}

// ---------------------------------------------------------------------------
// Public functions (names and return shapes unchanged)
// ---------------------------------------------------------------------------

export async function list_tools() {
  const tools = await loadToolSchemas();
  return tools.map((t) => ({
    name: t.name,
    description: t.description || "",
    inputSchema: t.inputSchema || {},
  }));
}

export async function call_tool(toolName, args = "{}") {
  if (!toolName) throw new Error("toolName is required");
  const parsedArgs = typeof args === "string" ? JSON.parse(args || "{}") : args || {};

  let paramHeaders = {};
  if (state.era !== "legacy") {
    // Mirroring x-mcp-header parameters is a MUST for modern clients, and
    // needs the tool's schema. Unknown era: the tools/list probe settles it.
    if (!state.toolSchemas) await loadToolSchemas();
    if (state.era !== "legacy") {
      paramHeaders = headerParamsFor(state.toolSchemas.get(toolName), parsedArgs);
    }
  }

  let raw;
  try {
    raw = await rpc("tools/call", { name: toolName, arguments: parsedArgs }, paramHeaders);
  } catch (err) {
    // Spec: on HeaderMismatch re-read tools/list (schema may have changed), retry once.
    if (err instanceof McpHttpError && err.rpcError?.code === HEADER_MISMATCH && state.era === "modern") {
      await loadToolSchemas();
      paramHeaders = headerParamsFor(state.toolSchemas.get(toolName), parsedArgs);
      raw = await rpc("tools/call", { name: toolName, arguments: parsedArgs }, paramHeaders);
    } else {
      throw err;
    }
  }
  const result = completeResult(raw, "tools/call");
  const content = result.content || [];
  const texts = content
    .filter((c) => c.type === "text")
    .map((c) => c.text);
  const images = content
    .filter((c) => c.type === "image")
    .map((c) => ({ mimeType: c.mimeType, data: c.data?.slice(0, 200) + "..." }));
  return {
    tool: toolName,
    isError: result.isError || false,
    text: texts.join("\n"),
    images: images.length > 0 ? images : undefined,
    rawContentCount: content.length,
  };
}

export async function list_resources() {
  const resources = await listAll("resources/list", "resources");
  return resources.map((r) => ({
    uri: r.uri,
    name: r.name || "",
    description: r.description || "",
    mimeType: r.mimeType || "text/plain",
  }));
}

export async function read_resource(uri) {
  if (!uri) throw new Error("uri is required");
  const result = completeResult(await rpc("resources/read", { uri }), "resources/read");
  const contents = result.contents || [];
  return contents.map((c) => ({
    uri: c.uri,
    mimeType: c.mimeType || "text/plain",
    text: c.text ? c.text.slice(0, 50000) : undefined,
    blob: c.blob ? c.blob.slice(0, 200) + "..." : undefined,
  }));
}

// CLI dispatch
if (process.argv[1]?.endsWith("mcp-bridge.mjs")) {
  const [fn, ...args] = process.argv.slice(2);
  const dispatch = { list_tools, call_tool, list_resources, read_resource };
  if (!dispatch[fn]) {
    console.error(`Usage: node mcp-bridge.mjs <list_tools|call_tool|list_resources|read_resource> [args...]`);
    process.exit(1);
  }
  try {
    const result = await dispatch[fn](...args);
    await close();
    console.log(JSON.stringify(result, null, 2));
  } catch (err) {
    await close();
    console.error(`Error: ${err.message}`);
    process.exit(1);
  }
}
