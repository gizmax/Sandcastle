/**
 * Composio connector - execute business app actions via the Composio API.
 * Dual-mode: importable functions + CLI dispatch.
 *
 * Targets API v3. The v2 vocabulary was renamed wholesale: actions became
 * tools, apps became toolkits, and execution moved from a body-addressed
 * POST /actions/execute to POST /tools/execute/{tool_slug}.
 *
 * Credentials: TOOL_COMPOSIO_API_KEY
 * Optional:    TOOL_COMPOSIO_USER_ID - default user whose connected accounts
 *              are used when a call does not name one.
 */

const API_KEY = process.env.TOOL_COMPOSIO_API_KEY || "";
const USER_ID = process.env.TOOL_COMPOSIO_USER_ID || "";
const BASE = process.env.TOOL_COMPOSIO_BASE_URL || "https://backend.composio.dev/api/v3";

async function api(path, method = "GET", body = null) {
  if (!API_KEY) throw new Error("TOOL_COMPOSIO_API_KEY is not configured");
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 60000);
  const opts = {
    method,
    headers: {
      "x-api-key": API_KEY,
      "Content-Type": "application/json",
    },
    signal: controller.signal,
  };
  if (body) opts.body = JSON.stringify(body);
  try {
    const resp = await fetch(`${BASE}${path}`, opts);
    if (!resp.ok) {
      const text = await resp.text().catch(() => "");
      throw new Error(`Composio API ${resp.status}: ${text.slice(0, 500)}`);
    }
    return resp.json();
  } finally {
    clearTimeout(timer);
  }
}

function requireSlug(actionName) {
  if (!actionName || typeof actionName !== "string") {
    throw new Error("actionName (tool slug) is required");
  }
  return encodeURIComponent(actionName);
}

export async function execute_action(actionName, params = {}, connectedAccountId = "") {
  const slug = requireSlug(actionName);
  const payload = { arguments: params || {} };
  if (connectedAccountId) payload.connected_account_id = connectedAccountId;
  const user = USER_ID;
  if (user) payload.user_id = user;

  const data = await api(`/tools/execute/${slug}`, "POST", payload);
  // v3 reports tool-level failure in the envelope, not the HTTP status.
  if (data.successful === false || data.error) {
    throw new Error(`Composio action error: ${data.error || "execution failed"}`);
  }
  return data.data ?? data;
}

export async function list_actions(appName = "", limit = 20) {
  let path = `/tools?limit=${limit}`;
  if (appName) path += `&toolkit_slug=${encodeURIComponent(appName)}`;
  const data = await api(path);
  return (data.items || []).map((a) => ({
    name: a.slug || a.name,
    displayName: a.name || a.displayName,
    description: a.description,
    appName: a.toolkit?.slug || a.toolkit_slug || a.appName,
  }));
}

export async function list_apps(limit = 50) {
  const data = await api(`/toolkits?limit=${limit}`);
  return (data.items || []).map((a) => ({
    name: a.slug || a.name,
    displayName: a.name || a.displayName,
    categories: a.meta?.categories || a.categories,
  }));
}

export async function get_action_schema(actionName) {
  const slug = requireSlug(actionName);
  const data = await api(`/tools/${slug}`);
  return {
    name: data.slug || data.name,
    displayName: data.name || data.displayName,
    description: data.description,
    parameters: data.input_parameters || data.parameters,
    response: data.output_parameters || data.response,
  };
}

// CLI dispatch
if (process.argv[1]?.endsWith("composio.mjs")) {
  const [fn, ...args] = process.argv.slice(2);
  const dispatch = { execute_action, list_actions, list_apps, get_action_schema };
  if (!dispatch[fn]) {
    console.error(
      `Usage: node composio.mjs <execute_action|list_actions|list_apps|get_action_schema> [args...]`
    );
    process.exit(1);
  }
  try {
    // Parse JSON args if provided
    const parsed = args.map((a) => {
      try { return JSON.parse(a); } catch { return a; }
    });
    const result = await dispatch[fn](...parsed);
    console.log(JSON.stringify(result, null, 2));
  } catch (err) {
    console.error(`Error: ${err.message}`);
    process.exit(1);
  }
}
