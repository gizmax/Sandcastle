/**
 * Zendesk connector - create and manage support tickets.
 * Dual-mode: importable functions + CLI dispatch.
 *
 * Credentials (auth is chosen by which variables are set, in this order):
 *   1. OAuth access token:      TOOL_ZENDESK_SUBDOMAIN + TOOL_ZENDESK_OAUTH_TOKEN
 *   2. OAuth client credentials: TOOL_ZENDESK_SUBDOMAIN + TOOL_ZENDESK_CLIENT_ID
 *      + TOOL_ZENDESK_CLIENT_SECRET (optional TOOL_ZENDESK_OAUTH_SCOPE,
 *      default "read write"); a bearer token is fetched from /oauth/tokens.
 *   3. API token (deprecated):  TOOL_ZENDESK_SUBDOMAIN + TOOL_ZENDESK_EMAIL
 *      + TOOL_ZENDESK_API_TOKEN, sent as Basic {email}/token:{api_token}.
 *
 * Zendesk is removing API tokens: no new tokens since 2026-10-27, and every
 * remaining token is permanently deactivated on 2027-04-30. OAuth is the
 * documented replacement.
 * https://support.zendesk.com/hc/en-us/articles/10851263566234
 */

const SUBDOMAIN = process.env.TOOL_ZENDESK_SUBDOMAIN || "";
const EMAIL = process.env.TOOL_ZENDESK_EMAIL || "";
const API_TOKEN = process.env.TOOL_ZENDESK_API_TOKEN || "";
const OAUTH_TOKEN = process.env.TOOL_ZENDESK_OAUTH_TOKEN || "";
const CLIENT_ID = process.env.TOOL_ZENDESK_CLIENT_ID || "";
const CLIENT_SECRET = process.env.TOOL_ZENDESK_CLIENT_SECRET || "";
const OAUTH_SCOPE = process.env.TOOL_ZENDESK_OAUTH_SCOPE || "read write";
const ORIGIN = `https://${SUBDOMAIN}.zendesk.com`;
const BASE = `${ORIGIN}/api/v2`;

/** Which auth path the configured env selects: "oauth_token" | "client_credentials" | "api_token". */
export function authMode() {
  if (OAUTH_TOKEN) return "oauth_token";
  if (CLIENT_ID && CLIENT_SECRET) return "client_credentials";
  if (EMAIL && API_TOKEN) return "api_token";
  return null;
}

let _accessToken = null;

async function fetchClientCredentialsToken() {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 30000);
  try {
    const resp = await fetch(`${ORIGIN}/oauth/tokens`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        grant_type: "client_credentials",
        client_id: CLIENT_ID,
        client_secret: CLIENT_SECRET,
        scope: OAUTH_SCOPE,
      }),
      signal: controller.signal,
    });
    if (!resp.ok) {
      const text = await resp.text();
      throw new Error(`Zendesk OAuth ${resp.status}: ${text.slice(0, 500)}`);
    }
    const data = await resp.json();
    if (!data.access_token) throw new Error("Zendesk OAuth response had no access_token");
    return data.access_token;
  } finally {
    clearTimeout(timer);
  }
}

async function authorization(refresh = false) {
  const mode = authMode();
  if (!SUBDOMAIN || !mode) {
    throw new Error(
      "Zendesk is not configured: set TOOL_ZENDESK_SUBDOMAIN and either " +
        "TOOL_ZENDESK_OAUTH_TOKEN, or TOOL_ZENDESK_CLIENT_ID + TOOL_ZENDESK_CLIENT_SECRET, " +
        "or (deprecated until 2027-04-30) TOOL_ZENDESK_EMAIL + TOOL_ZENDESK_API_TOKEN",
    );
  }
  if (mode === "oauth_token") return `Bearer ${OAUTH_TOKEN}`;
  if (mode === "client_credentials") {
    if (!_accessToken || refresh) _accessToken = await fetchClientCredentialsToken();
    return `Bearer ${_accessToken}`;
  }
  return `Basic ${Buffer.from(`${EMAIL}/token:${API_TOKEN}`).toString("base64")}`;
}

async function api(path, method = "GET", body = null, retried = false) {
  const auth = await authorization(retried);
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 30000);
  const opts = {
    method,
    headers: {
      "Authorization": auth,
      "Content-Type": "application/json",
    },
    signal: controller.signal,
  };
  if (body) opts.body = JSON.stringify(body);
  try {
    const resp = await fetch(`${BASE}${path}`, opts);
    // Client-credentials tokens expire (30 min default) with no refresh token:
    // fetch a new one once on 401.
    if (resp.status === 401 && !retried && authMode() === "client_credentials") {
      await resp.text().catch(() => "");
      return api(path, method, body, true);
    }
    if (!resp.ok) {
      const text = await resp.text();
      throw new Error(`Zendesk API ${resp.status}: ${text.slice(0, 500)}`);
    }
    return resp.json();
  } finally {
    clearTimeout(timer);
  }
}

export async function create_ticket(subject, description, priority = "normal", requester_email = "") {
  const ticket = { subject, description, priority };
  if (requester_email) ticket.requester = { email: requester_email };
  const data = await api("/tickets.json", "POST", { ticket });
  return { id: data.ticket.id, url: data.ticket.url, status: data.ticket.status };
}

export async function get_tickets(query = "", status = "", limit = 20) {
  if (query) {
    let searchQuery = query;
    if (status) searchQuery += ` status:${status}`;
    const data = await api(`/search.json?query=type:ticket ${encodeURIComponent(searchQuery)}&per_page=${limit}`);
    return data.results.map(formatTicket);
  }
  let path = `/tickets.json?per_page=${limit}`;
  const data = await api(path);
  let tickets = data.tickets;
  if (status) tickets = tickets.filter((t) => t.status === status);
  return tickets.map(formatTicket);
}

function formatTicket(t) {
  return {
    id: t.id,
    subject: t.subject,
    status: t.status,
    priority: t.priority,
    requester_id: t.requester_id,
    created_at: t.created_at,
  };
}

export async function update_ticket(ticket_id, status = "", comment = "", priority = "") {
  const ticket = {};
  if (status) ticket.status = status;
  if (priority) ticket.priority = priority;
  if (comment) ticket.comment = { body: comment, public: true };
  const data = await api(`/tickets/${ticket_id}.json`, "PUT", { ticket });
  return { id: data.ticket.id, status: data.ticket.status, updated: true };
}

// CLI dispatch
if (process.argv[1]?.endsWith("zendesk.mjs")) {
  const [fn, ...args] = process.argv.slice(2);
  const dispatch = { create_ticket, get_tickets, update_ticket };
  if (!dispatch[fn]) {
    console.error(`Usage: node zendesk.mjs <create_ticket|get_tickets|update_ticket> [args...]`);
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
