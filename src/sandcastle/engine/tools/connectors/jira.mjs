/**
 * Jira connector - create, search, and manage issues via Jira REST API.
 * Dual-mode: importable functions + CLI dispatch.
 *
 * Credentials: TOOL_JIRA_API_TOKEN, TOOL_JIRA_BASE_URL, TOOL_JIRA_EMAIL
 */

const TOKEN = process.env.TOOL_JIRA_API_TOKEN || "";
const BASE_URL = (process.env.TOOL_JIRA_BASE_URL || "").replace(/\/$/, "");
const EMAIL = process.env.TOOL_JIRA_EMAIL || "";

const AUTH = Buffer.from(`${EMAIL}:${TOKEN}`).toString("base64");

function requireConfig() {
  const missing = [];
  if (!BASE_URL) missing.push("TOOL_JIRA_BASE_URL");
  if (!EMAIL) missing.push("TOOL_JIRA_EMAIL");
  if (!TOKEN) missing.push("TOOL_JIRA_API_TOKEN");
  if (missing.length) {
    throw new Error(`Jira is not configured: missing ${missing.join(", ")}`);
  }
}

async function api(path, method = "GET", body = null) {
  requireConfig();
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 30000);
  const opts = {
    method,
    headers: {
      "Authorization": `Basic ${AUTH}`,
      "Content-Type": "application/json",
      "Accept": "application/json",
    },
    signal: controller.signal,
  };
  if (body) opts.body = JSON.stringify(body);
  const resp = await fetch(`${BASE_URL}/rest/api/3${path}`, opts);
  clearTimeout(timer);
  if (!resp.ok) {
    const text = await resp.text();
    if (resp.status === 410) {
      throw new Error(
        `Jira API 410 Gone for ${path} - this endpoint has been removed by Atlassian. ${text.slice(0, 300)}`,
      );
    }
    throw new Error(`Jira API ${resp.status}: ${text.slice(0, 500)}`);
  }
  return resp.json();
}

export async function create_issue(project, summary, description = "", issue_type = "Task") {
  const data = await api("/issue", "POST", {
    fields: {
      project: { key: project },
      summary,
      description: {
        type: "doc",
        version: 1,
        content: [{ type: "paragraph", content: [{ type: "text", text: description || summary }] }],
      },
      issuetype: { name: issue_type },
    },
  });
  return { key: data.key, id: data.id, self: data.self };
}

function validateIssueKey(key) {
  if (!key || typeof key !== "string") throw new Error("issue_key is required");
  // Jira issue keys: PROJECT-123
  if (!/^[A-Z][A-Z0-9_]+-\d+$/i.test(key)) {
    throw new Error(`Invalid Jira issue key format: '${key.slice(0, 50)}'`);
  }
  return key;
}

export async function get_issue(issue_key) {
  validateIssueKey(issue_key);
  const data = await api(`/issue/${issue_key}`);
  return {
    key: data.key,
    summary: data.fields.summary,
    status: data.fields.status?.name,
    assignee: data.fields.assignee?.displayName,
    priority: data.fields.priority?.name,
    description: data.fields.description,
  };
}

// Fields the mapper below reads. The /search/jql endpoint returns only `id`
// unless fields are requested explicitly - the old /search defaulted to
// *navigable, so omitting this silently returns empty summaries.
const SEARCH_FIELDS = ["summary", "status", "assignee"];

export async function search_issues(jql, max_results = 20, next_page_token = "") {
  if (!jql || typeof jql !== "string") throw new Error("jql is required");
  // GET /rest/api/3/search was removed by Atlassian (410 Gone) and replaced by
  // POST /rest/api/3/search/jql, which paginates with nextPageToken, not startAt.
  const body = {
    jql,
    maxResults: Number(max_results),
    fields: SEARCH_FIELDS,
  };
  if (next_page_token) body.nextPageToken = next_page_token;

  const data = await api("/search/jql", "POST", body);
  const issues = (data.issues || []).map((i) => ({
    key: i.key,
    summary: i.fields?.summary,
    status: i.fields?.status?.name,
    assignee: i.fields?.assignee?.displayName,
  }));
  return {
    issues,
    nextPageToken: data.nextPageToken || null,
    isLast: data.isLast ?? !data.nextPageToken,
  };
}

export async function add_comment(issue_key, body) {
  validateIssueKey(issue_key);
  const data = await api(`/issue/${issue_key}/comment`, "POST", {
    body: {
      type: "doc",
      version: 1,
      content: [{ type: "paragraph", content: [{ type: "text", text: body }] }],
    },
  });
  return { id: data.id, created: data.created };
}

// CLI dispatch
if (process.argv[1]?.endsWith("jira.mjs")) {
  const [fn, ...args] = process.argv.slice(2);
  const dispatch = { create_issue, get_issue, search_issues, add_comment };
  if (!dispatch[fn]) {
    console.error(`Usage: node jira.mjs <create_issue|get_issue|search_issues|add_comment> [args...]`);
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
