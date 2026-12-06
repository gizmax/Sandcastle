/**
 * ABRA Gen (ABRA Software) connector - firms, issued invoices, received
 * (sales) orders, store cards. Talks to the ABRA Gen Web API (REST).
 * Dual-mode: importable functions + CLI dispatch.
 *
 * Credentials:
 *   TOOL_ABRA_BASE_URL    API server root, e.g. https://abra.example.cz:699
 *   TOOL_ABRA_CONNECTION  connection name or alias - the first path segment
 *                         ("data", "demodata" in ABRA's examples)
 *   TOOL_ABRA_USERNAME    ABRA Gen login
 *   TOOL_ABRA_PASSWORD    password, or an API token (sent in the password slot)
 *   TOOL_ABRA_INVOICE_DOCQUEUE_ID  optional default document queue (řada
 *                         dokladů) for create_issued_invoice
 *
 * Everything below follows the ABRA Gen help, Part53_API (help.abra.eu):
 *
 * - URI: /{connection}/{collection}[/{ID}], where the collection is the
 *   business-object name without the TNx prefix, in plural, lower case
 *   (TNxIssuedInvoice -> issuedinvoices). No /api/v1 prefix.
 *   https://help.abra.eu/cs/25.3/G3/Content/Part53_API/URI_structure.htm
 * - Queries are URL parameters select / where / orderby / skip / take, with
 *   `as` aliases, dotted links (Firm_ID.Name), eq/ne/gt/ge/lt/le/like (`*`
 *   wildcard)/in, and/or/not, single-quoted strings and lower()/upper().
 *   https://help.abra.eu/cs/25.3/G3/Content/Part53_API/examples_basic_queries.htm
 *   https://help.abra.eu/cs/25.3/G3/Content/Part53_API/query_language.htm
 * - A collection GET returns a bare JSON array (no envelope). POST creates
 *   and answers 201 with the object; `select` on POST limits what comes back.
 * - Documents with rows are created in one POST with a `rows` array; row type
 *   1 is a text/amount row carrying `totalprice`, row type 3 a store row.
 *   https://help.abra.eu/cs/25.3/G3/Content/TutorialAPI/TutorialAPI_basic_querying.htm
 * - Auth: HTTP Basic over UTF-8 "login:password|token". A colon in the login
 *   is refused ({"error":"Unauthorized"}) and ";" in the password starts the
 *   lock-connection suffix, so both are rejected here before the network.
 *   https://help.abra.eu/cs/25.3/G3/Content/Part53_API/authentization.htm
 * - Errors are JSON with title/description/error_code (some auth errors use
 *   {"error": ...}).
 *
 * The documentation does not say how to escape an apostrophe inside a string
 * literal, so values containing one are refused rather than guessed at.
 * Return shapes and what could not be mapped are recorded in
 * docs/design/049-connectors.md ("abra: rewritten onto the ABRA Gen Web API").
 */

const BASE_URL = (process.env.TOOL_ABRA_BASE_URL || "").replace(/\/+$/, "");
const CONNECTION = process.env.TOOL_ABRA_CONNECTION || "";
const USERNAME = process.env.TOOL_ABRA_USERNAME || "";
const PASSWORD = process.env.TOOL_ABRA_PASSWORD || "";
const DEFAULT_DOCQUEUE = process.env.TOOL_ABRA_INVOICE_DOCQUEUE_ID || "";

// The docs give no default or maximum for `take`; this ceiling is ours, so a
// stray limit cannot pull a whole ledger into one response.
export const MAX_TAKE = 500;

function config() {
  const missing = [];
  if (!BASE_URL) missing.push("TOOL_ABRA_BASE_URL");
  if (!CONNECTION) missing.push("TOOL_ABRA_CONNECTION");
  if (!USERNAME) missing.push("TOOL_ABRA_USERNAME");
  if (!PASSWORD) missing.push("TOOL_ABRA_PASSWORD");
  if (missing.length) throw new Error(`ABRA: missing ${missing.join(", ")}`);
  if (USERNAME.includes(":")) throw new Error("ABRA: the login may not contain ':' (Basic auth separator)");
  if (PASSWORD.includes(";")) {
    throw new Error("ABRA: the password/token may not contain ';' (ABRA reads it as the lock-connection separator)");
  }
}

/** A single-quoted ABRA string literal. Apostrophe escaping is undocumented. */
function lit(value, what) {
  const s = String(value);
  if (s.includes("'")) throw new Error(`ABRA: ${what} may not contain an apostrophe (escaping is not documented)`);
  return `'${s}'`;
}

function take(limit, fallback) {
  const n = parseInt(limit ?? fallback, 10);
  if (!Number.isInteger(n) || n < 1) throw new Error(`ABRA: limit must be a positive integer, got ${limit}`);
  return Math.min(n, MAX_TAKE);
}

async function api(collection, { method = "GET", params = {}, body = null } = {}) {
  config();
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 30000);
  const auth = Buffer.from(`${USERNAME}:${PASSWORD}`, "utf8").toString("base64");
  const qs = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null && v !== "") qs.set(k, String(v));
  const query = qs.toString();
  const url = `${BASE_URL}/${encodeURIComponent(CONNECTION)}/${collection}${query ? `?${query}` : ""}`;
  const opts = {
    method,
    headers: { Authorization: `Basic ${auth}`, Accept: "application/json" },
    signal: controller.signal,
  };
  if (body) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  try {
    const resp = await fetch(url, opts);
    const text = await resp.text();
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch { /* not JSON */ }
    if (!resp.ok) {
      let detail = text.slice(0, 500);
      if (data && typeof data === "object") {
        if (data.title || data.description) {
          detail = [data.title, data.description].filter(Boolean).join(" - ");
          if (data.error_code !== undefined) detail += ` (error_code ${data.error_code})`;
        } else if (data.error) {
          detail = String(data.error);
        }
      }
      throw new Error(`ABRA API ${resp.status}: ${detail}`);
    }
    return data;
  } finally {
    clearTimeout(timer);
  }
}

/** Field lookup that does not depend on the casing ABRA echoes back. */
function pick(obj, name) {
  if (!obj || typeof obj !== "object") return undefined;
  if (name in obj) return obj[name];
  const lower = name.toLowerCase();
  for (const [k, v] of Object.entries(obj)) if (k.toLowerCase() === lower) return v;
  return undefined;
}
const val = (obj, name) => {
  const v = pick(obj, name);
  return v === undefined || v === "" ? null : v;
};
const rows = (data) => (Array.isArray(data) ? data : []);
const and = (...parts) => parts.filter(Boolean).join(" and ") || undefined;

export async function get_firms(query = "", limit = 20) {
  // Current, visible firm records only: a "major correction" leaves the old
  // record behind with Firm_ID pointing at its successor. Same condition as
  // ABRA's own Eshop Postman collection uses.
  const filters = ["Firm_ID = null", "Hidden = 'N'"];
  if (query) {
    const q = String(query);
    filters.push(`(lower(Name) like ${lit(`*${q.toLowerCase()}*`, "query")} or OrgIdentNumber eq ${lit(q, "query")})`);
  }
  const data = await api("firms", {
    params: {
      select: "ID,Code,Name,OrgIdentNumber,VATIdentNumber,ResidenceAddress_ID.City as City,ResidenceAddress_ID.EMail as EMail",
      where: and(...filters),
      orderby: "Name",
      take: take(limit, 20),
    },
  });
  return rows(data).map((f) => ({
    id: val(f, "ID"),
    code: val(f, "Code"),
    name: val(f, "Name"),
    ico: val(f, "OrgIdentNumber"),
    dic: val(f, "VATIdentNumber"),
    email: val(f, "EMail"),
    city: val(f, "City"),
  }));
}

export async function get_issued_invoices(firm_id = "", status = "", limit = 20, where = "") {
  if (status) {
    throw new Error(
      "ABRA: issued invoices have no single status field in the Web API; filter with the "
        + "`where` argument instead (ABRA query language, e.g. \"DueDate$DATE lt '2026-12-01'\")",
    );
  }
  const data = await api("issuedinvoices", {
    params: {
      select: "ID,DisplayName,Firm_ID.Name as FirmName,Amount,Currency_ID.Code as CurrencyCode,DocDate$DATE,DueDate$DATE",
      where: and(firm_id ? `Firm_ID eq ${lit(firm_id, "firm_id")}` : "", where ? `(${where})` : ""),
      orderby: "DocDate$DATE desc",
      take: take(limit, 20),
    },
  });
  return rows(data).map((inv) => ({
    id: val(inv, "ID"),
    document_number: val(inv, "DisplayName"),
    firm_name: val(inv, "FirmName"),
    total: val(inv, "Amount"),
    currency: val(inv, "CurrencyCode"),
    status: null,
    date_issued: val(inv, "DocDate$DATE"),
    date_due: val(inv, "DueDate$DATE"),
  }));
}

/**
 * Create an issued invoice. Each input row {text, quantity, unit_price} is a
 * row of type 1 (text + amount), which carries only a total, so quantity and
 * unit_price are multiplied into TotalPrice. Optional per-row division_id and
 * vatrate_id are passed through as Division_ID / VATRate_ID; a tenant may
 * require them.
 */
export async function create_issued_invoice(firm_id, rows_ = [], due_days = 14, docqueue_id = "") {
  const list = typeof rows_ === "string" ? JSON.parse(rows_) : rows_;
  const docqueue = docqueue_id || DEFAULT_DOCQUEUE;
  if (!firm_id) throw new Error("ABRA: firm_id is required");
  if (!docqueue) {
    throw new Error(
      "ABRA: an issued invoice needs a document queue. Pass docqueue_id or set "
        + "TOOL_ABRA_INVOICE_DOCQUEUE_ID (list them with docqueues?select=ID,Code&where=DocumentType eq '03')",
    );
  }
  if (!Array.isArray(list) || list.length === 0) throw new Error("ABRA: at least one invoice row is required");
  const body = {
    DocQueue_ID: String(docqueue),
    Firm_ID: String(firm_id),
    DueTerm: parseInt(due_days, 10),
    Rows: list.map((r) => {
      const qty = r.quantity === undefined || r.quantity === null ? 1 : Number(r.quantity);
      const price = Number(r.unit_price);
      if (!Number.isFinite(qty) || !Number.isFinite(price)) {
        throw new Error("ABRA: every row needs a numeric unit_price (and quantity, default 1)");
      }
      const row = { RowType: 1, Text: String(r.text ?? ""), TotalPrice: Math.round(qty * price * 100) / 100 };
      if (r.division_id) row.Division_ID = String(r.division_id);
      if (r.vatrate_id) row.VATRate_ID = String(r.vatrate_id);
      return row;
    }),
  };
  const data = await api("issuedinvoices", {
    method: "POST",
    params: { select: "ID,DisplayName,Amount" },
    body,
  });
  return {
    id: val(data, "ID"),
    document_number: val(data, "DisplayName"),
    total: val(data, "Amount"),
  };
}

/** Sales orders are "received orders" (objednávky přijaté) in ABRA Gen. */
export async function get_orders(firm_id = "", limit = 20) {
  const data = await api("receivedorders", {
    params: {
      select: "ID,DisplayName,Firm_ID.Name as FirmName,Amount,PMState_ID.Code as PMStateCode,DocDate$DATE",
      where: firm_id ? `Firm_ID eq ${lit(firm_id, "firm_id")}` : undefined,
      orderby: "DocDate$DATE desc",
      take: take(limit, 20),
    },
  });
  return rows(data).map((o) => ({
    id: val(o, "ID"),
    document_number: val(o, "DisplayName"),
    firm_name: val(o, "FirmName"),
    total: val(o, "Amount"),
    status: val(o, "PMStateCode"),
    date_created: val(o, "DocDate$DATE"),
  }));
}

/**
 * Stock per store card and store. Quantities live on store subcards
 * (storesubcards: StoreCard_ID, Store_ID, Quantity), one per card and store.
 */
export async function get_store_cards(query = "", store_id = "", limit = 50) {
  const filters = [];
  if (store_id) filters.push(`Store_ID eq ${lit(store_id, "store_id")}`);
  if (query) {
    const q = String(query);
    filters.push(
      `(lower(StoreCard_ID.Name) like ${lit(`*${q.toLowerCase()}*`, "query")} or StoreCard_ID.Code eq ${lit(q, "query")})`,
    );
  }
  const data = await api("storesubcards", {
    params: {
      select: "StoreCard_ID,StoreCard_ID.Code as Code,StoreCard_ID.Name as Name,Store_ID,Store_ID.Name as StoreName,Quantity,StoreCard_ID.MainUnitCode as Unit",
      where: and(...filters),
      orderby: "StoreCard_ID.Code",
      take: take(limit, 50),
    },
  });
  return rows(data).map((s) => ({
    id: val(s, "StoreCard_ID"),
    code: val(s, "Code"),
    name: val(s, "Name"),
    store_id: val(s, "Store_ID"),
    store_name: val(s, "StoreName"),
    quantity: val(s, "Quantity"),
    unit: val(s, "Unit"),
  }));
}

// CLI dispatch
if (process.argv[1]?.endsWith("abra.mjs")) {
  const [fn, ...args] = process.argv.slice(2);
  const dispatch = {
    get_firms,
    get_issued_invoices,
    create_issued_invoice,
    get_orders,
    get_store_cards,
  };
  if (!dispatch[fn]) {
    console.error(
      `Usage: node abra.mjs <${Object.keys(dispatch).join("|")}> [args...]`,
    );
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
