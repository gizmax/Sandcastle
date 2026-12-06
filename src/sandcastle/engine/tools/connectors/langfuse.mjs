/**
 * Langfuse connector - LLM observability via Langfuse API.
 * Dual-mode: importable functions + CLI dispatch.
 *
 * Credentials: TOOL_LANGFUSE_SECRET_KEY, TOOL_LANGFUSE_PUBLIC_KEY, TOOL_LANGFUSE_HOST
 *
 * Writes use the OTLP/HTTP endpoint (/api/public/otel/v1/traces) and reads use
 * GET /api/public/v2/observations. Self-hosted Langfuse must be recent enough
 * to serve both (v3.22+ for OTLP; the v2 observations API on current v4).
 */

import { randomBytes } from "node:crypto";

const SECRET_KEY = process.env.TOOL_LANGFUSE_SECRET_KEY || "";
const PUBLIC_KEY = process.env.TOOL_LANGFUSE_PUBLIC_KEY || "";
const HOST = (process.env.TOOL_LANGFUSE_HOST || "https://cloud.langfuse.com").replace(/\/$/, "");
const TIMEOUT = 30_000;

function makeSignal() {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), TIMEOUT);
  return { signal: controller.signal, clear: () => clearTimeout(timer) };
}

function authHeader() {
  // Basic auth: public_key:secret_key
  return "Basic " + Buffer.from(`${PUBLIC_KEY}:${SECRET_KEY}`).toString("base64");
}

async function api(path, method = "GET", body = null) {
  const { signal, clear } = makeSignal();
  try {
    const opts = {
      method,
      signal,
      headers: {
        "Content-Type": "application/json",
        "Authorization": authHeader(),
      },
    };
    if (body) opts.body = JSON.stringify(body);
    const resp = await fetch(`${HOST}${path}`, opts);
    if (!resp.ok) {
      const text = await resp.text().catch(() => "");
      throw new Error(`Langfuse API ${resp.status}: ${text.slice(0, 500)}`);
    }
    const ct = resp.headers.get("content-type") || "";
    if (ct.includes("application/json")) return resp.json();
    return { ok: true };
  } finally {
    clear();
  }
}

// Langfuse Cloud removed POST /traces, POST /generations, POST /ingestion and
// GET /traces/{id} on 2026-11-16. Writes now go through the OTLP/HTTP endpoint
// (JSON encoding) and reads through GET /v2/observations.
// https://langfuse.com/faq/all/deprecated-api-migration
const OTLP_PATH = "/api/public/otel/v1/traces";

function randomHex(bytes) {
  return randomBytes(bytes).toString("hex");
}

function nowNanos() {
  return (BigInt(Date.now()) * 1_000_000n).toString();
}

function attr(key, value) {
  if (typeof value === "boolean") return { key, value: { boolValue: value } };
  if (typeof value === "number" && Number.isInteger(value)) {
    return { key, value: { intValue: String(value) } };
  }
  if (typeof value === "number") return { key, value: { doubleValue: value } };
  return { key, value: { stringValue: typeof value === "string" ? value : JSON.stringify(value) } };
}

/** Langfuse/OTel trace ids are 32 lowercase hex characters. */
function normalizeTraceId(traceId) {
  const id = String(traceId || "").trim().toLowerCase();
  if (!/^[0-9a-f]{32}$/.test(id) || /^0+$/.test(id)) {
    throw new Error(
      `Langfuse trace id must be 32 hex characters (OpenTelemetry format), got '${traceId}'. ` +
        "Use the id returned by create_trace.",
    );
  }
  return id;
}

async function exportSpan(span) {
  const now = nowNanos();
  const body = {
    resourceSpans: [
      {
        resource: { attributes: [attr("service.name", "sandcastle")] },
        scopeSpans: [
          {
            scope: { name: "sandcastle-langfuse-connector", version: "2.0.0" },
            spans: [
              {
                kind: 1,
                startTimeUnixNano: now,
                endTimeUnixNano: now,
                status: {},
                ...span,
              },
            ],
          },
        ],
      },
    ],
  };
  const { signal, clear } = makeSignal();
  try {
    const resp = await fetch(`${HOST}${OTLP_PATH}`, {
      method: "POST",
      signal,
      headers: {
        "Content-Type": "application/json",
        "Authorization": authHeader(),
        // Without this header ingestion can be delayed by up to 10 minutes.
        "x-langfuse-ingestion-version": "4",
      },
      body: JSON.stringify(body),
    });
    if (!resp.ok) {
      const text = await resp.text().catch(() => "");
      throw new Error(`Langfuse OTLP ${resp.status}: ${text.slice(0, 500)}`);
    }
    // A partial success reports rejected spans in an otherwise 200 response.
    const data = await resp.json().catch(() => ({}));
    const rejected = Number(data?.partialSuccess?.rejectedSpans || 0);
    if (rejected > 0) {
      throw new Error(`Langfuse rejected the span: ${data.partialSuccess.errorMessage || "no reason given"}`);
    }
  } finally {
    clear();
  }
}

/** Map legacy usage keys onto Langfuse usage_details (input/output/total). */
function usageDetails(usage) {
  const u = usage || {};
  const out = {};
  const pick = (...keys) => keys.map((k) => u[k]).find((v) => typeof v === "number");
  const input = pick("input", "promptTokens", "prompt_tokens", "input_tokens");
  const output = pick("output", "completionTokens", "completion_tokens", "output_tokens");
  const total = pick("total", "totalTokens", "total_tokens");
  if (input !== undefined) out.input = input;
  if (output !== undefined) out.output = output;
  if (total !== undefined) out.total = total;
  for (const [k, v] of Object.entries(u)) {
    if (typeof v === "number" && !(k in out) && !/tokens$|Tokens$/.test(k) && !["input", "output", "total"].includes(k)) {
      out[k] = v;
    }
  }
  return out;
}

export async function create_trace(name, metadata = "{}") {
  const meta = typeof metadata === "string" ? JSON.parse(metadata) : metadata;
  const traceId = randomHex(16);
  const attributes = [
    attr("langfuse.trace.name", name),
    attr("langfuse.observation.type", "span"),
  ];
  for (const [k, v] of Object.entries(meta || {})) {
    attributes.push(attr(`langfuse.trace.metadata.${k}`, v));
    attributes.push(attr(`langfuse.observation.metadata.${k}`, v));
  }
  await exportSpan({ traceId, spanId: randomHex(8), name, attributes });
  return { id: traceId, name, metadata: meta };
}

export async function create_generation(trace_id, name, model, input, output, usage = "{}") {
  const traceId = normalizeTraceId(trace_id);
  const usageObj = typeof usage === "string" ? JSON.parse(usage) : usage;
  const inputObj = typeof input === "string" ? JSON.parse(input) : input;
  const outputObj = typeof output === "string" ? JSON.parse(output) : output;
  const spanId = randomHex(8);
  const attributes = [
    attr("langfuse.observation.type", "generation"),
    attr("langfuse.observation.model.name", model),
    attr("langfuse.observation.input", JSON.stringify(inputObj ?? null)),
    attr("langfuse.observation.output", JSON.stringify(outputObj ?? null)),
  ];
  const details = usageDetails(usageObj);
  if (Object.keys(details).length) {
    attributes.push(attr("langfuse.observation.usage_details", JSON.stringify(details)));
  }
  await exportSpan({ traceId, spanId, name, attributes });
  return { id: spanId, traceId, name };
}

export async function create_score(trace_id, name, value, comment = "") {
  // POST /api/public/scores is unaffected by the 2026-11-16 removals.
  const scoreValue = typeof value === "string" ? parseFloat(value) : value;
  const data = await api("/api/public/scores", "POST", {
    traceId: trace_id,
    name,
    value: scoreValue,
    comment: comment || undefined,
  });
  // The response documents only `id`; echo the rest from the request.
  return { id: data.id, traceId: data.traceId ?? trace_id, name: data.name ?? name, value: data.value ?? scoreValue };
}

const MAX_PAGES = 20;

export async function get_trace(trace_id) {
  const observations = [];
  let cursor;
  for (let page = 0; page < MAX_PAGES; page++) {
    const qs = new URLSearchParams({
      traceId: trace_id,
      fields: "core,basic,time,io,metadata,model,usage,trace_context",
      limit: "1000",
    });
    if (cursor) qs.set("cursor", cursor);
    const data = await api(`/api/public/v2/observations?${qs}`);
    observations.push(...(data.data || []));
    cursor = data.meta?.cursor;
    if (!cursor) break;
  }
  if (!observations.length) {
    throw new Error(`Langfuse trace ${trace_id} not found (no observations)`);
  }
  observations.sort((a, b) => String(a.startTime).localeCompare(String(b.startTime)));
  const root = observations.find((o) => o.isRootObservation || !o.parentObservationId) || observations[0];

  const sq = new URLSearchParams({ traceId: trace_id, limit: "100" });
  const scores = await api(`/api/public/v3/scores?${sq}`);

  return {
    id: trace_id,
    name: root.traceName ?? root.name ?? null,
    metadata: root.metadata ?? null,
    observations,
    scores: scores.data || [],
    createdAt: root.createdAt ?? root.startTime ?? null,
  };
}

// CLI dispatch
if (process.argv[1]?.endsWith("langfuse.mjs")) {
  const [fn, ...args] = process.argv.slice(2);
  const dispatch = { create_trace, create_generation, create_score, get_trace };
  if (!dispatch[fn]) {
    console.error(`Usage: node langfuse.mjs <${Object.keys(dispatch).join("|")}> [args...]`);
    process.exit(1);
  }
  try {
    const result = await dispatch[fn](...args);
    console.log(JSON.stringify(result, null, 2));
  } catch (err) {
    console.error(`Error: ${err.message}`);
    process.exit(1);
  }
}
