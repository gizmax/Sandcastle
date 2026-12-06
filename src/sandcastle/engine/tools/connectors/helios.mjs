/**
 * Helios iNuvio (Asseco Solutions) connector - contacts (organisations),
 * issued invoices, received orders, stock. Talks to the REST API that every
 * Inuvio Server publishes. Dual-mode: importable functions + CLI dispatch.
 *
 * Credentials:
 *   TOOL_HELIOS_BASE_URL   Inuvio Server root (serves /api/token and /api/v1)
 *   TOOL_HELIOS_USERNAME   Helios user (domain users as "domain\\user")
 *   TOOL_HELIOS_PASSWORD   its password
 *   TOOL_HELIOS_DATABASE   system name of the Helios database (dbName), e.g.
 *                          HeO3_Beta; GET /api/v1/databases/list lists them
 *   TOOL_HELIOS_WINDOWS_AUTH        optional "true" for NT authentication
 *   TOOL_HELIOS_INVOICE_SERIES      optional default document series
 *                                   (documentType) for create_invoice
 *
 * There is no static API key. TOOL_HELIOS_API_KEY was this connector's
 * invention; it is refused with an explanation.
 *
 * Grounding - the OpenAPI 3.0.3 definitions Asseco publishes for Inuvio
 * (the same documents every Inuvio Server serves), fetched 2026-12-06 from
 * https://public.helios.eu/inuvio/api/ :
 *
 * - Auth API (auth/Inuvio_doc_auth.json): POST /api/token with
 *   {username, password, windowsAuthentication} returns {token, license...}.
 *   The JWT goes in "Authorization: Bearer". It lives until DELETE /api/token
 *   or the server's session timeout; issuing one may start a Kernel instance
 *   (4-6 s), so it is cached per process and re-issued once on a 401.
 * - System API (system/Inuvio_doc_system.json): browses ("přehledy") at
 *   GET /api/v1/browses/data/{dbName}/{browseIdent} with select (comma list
 *   of Table.Column), filter, orderby, top, skip; the answer is
 *   {count, rows: [{row: {...}}]}. Per-browse definitions
 *   (browses/doc-api-browses-{n}.json) document the columns and the filter
 *   grammar: SQL-WHERE subset, strings in apostrophes with '' doubling, N'..'
 *   for Unicode, LIKE with % and _, IN, IS NULL, GETDATE().
 *   Browses used: 1 Organizace (TabCisOrg), 29 Vydané faktury
 *   (TabDokladyZbozi), 959 Došlé objednávky (TabDosleObjH02), 8 Stav skladu
 *   (TabStavSkladu), 2 Kmenové karty (TabKmenZbozi).
 * - Invoices API (invoices/Inuvio_doc_api_invoices.json):
 *   POST /api/v1/invoices/issued/{dbName} (required documentType,
 *   transactionDate; items with description, descriptionType, quantity,
 *   currencyAmount) -> 201 {invoiceId, warnings}; GET
 *   /api/v1/invoices/issued/{dbName}/{invoiceId}.
 * - Errors: {type, title, status, errors: {field: [msg]}, traceId}.
 * - Licences: browses need the System API licence and invoice creation the
 *   Issued Invoices API licence (tokenResult licenseSystemAPI /
 *   licenseIssuedInvoicesAPI).
 *
 * Return shapes and what could not be grounded are recorded in
 * docs/design/049-connectors.md ("helios: rewritten onto the Inuvio REST API").
 */

const BASE_URL = (process.env.TOOL_HELIOS_BASE_URL || "").replace(/\/+$/, "");
const USERNAME = process.env.TOOL_HELIOS_USERNAME || "";
const PASSWORD = process.env.TOOL_HELIOS_PASSWORD || "";
const DATABASE = process.env.TOOL_HELIOS_DATABASE || "";
const WINDOWS_AUTH = /^(1|true|yes)$/i.test(process.env.TOOL_HELIOS_WINDOWS_AUTH || "");
const DEFAULT_SERIES = process.env.TOOL_HELIOS_INVOICE_SERIES || "";
const LEGACY_API_KEY = process.env.TOOL_HELIOS_API_KEY || "";

// The docs give no maximum for `top`; this ceiling is ours.
export const MAX_TOP = 500;

const BROWSE = { organisations: 1, issuedInvoices: 29, receivedOrders: 959, stock: 8, stockCards: 2 };

function config() {
  if (LEGACY_API_KEY && !(USERNAME && PASSWORD)) {
    throw new Error(
      "Helios: TOOL_HELIOS_API_KEY is not supported - Helios iNuvio has no static API keys. "
        + "Set TOOL_HELIOS_USERNAME and TOOL_HELIOS_PASSWORD; the connector logs in at "
        + "POST /api/token for a session token.",
    );
  }
  const missing = [];
  if (!BASE_URL) missing.push("TOOL_HELIOS_BASE_URL");
  if (!USERNAME) missing.push("TOOL_HELIOS_USERNAME");
  if (!PASSWORD) missing.push("TOOL_HELIOS_PASSWORD");
  if (!DATABASE) missing.push("TOOL_HELIOS_DATABASE");
  if (missing.length) {
    throw new Error(
      `Helios: missing ${missing.join(", ")} (Helios iNuvio authenticates with a user login; `
        + "the former TOOL_HELIOS_API_KEY is not a Helios concept and is no longer used)",
    );
  }
}

async function send(url, opts) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 60000);
  try {
    const resp = await fetch(url, { ...opts, signal: controller.signal });
    const text = await resp.text();
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch { /* not JSON */ }
    return { resp, data, text };
  } finally {
    clearTimeout(timer);
  }
}

function errorText(status, data, text) {
  if (data && typeof data === "object") {
    const parts = [data.title || data.type].filter(Boolean);
    if (data.errors && typeof data.errors === "object") {
      for (const [k, v] of Object.entries(data.errors)) parts.push(`${k}: ${[].concat(v).join(", ")}`);
    }
    if (data.traceId) parts.push(`traceId ${data.traceId}`);
    if (parts.length) return `Helios API ${status}: ${parts.join("; ").slice(0, 500)}`;
  }
  return `Helios API ${status}: ${String(text || "").slice(0, 500)}`;
}

let _token = null;

async function login() {
  const { resp, data, text } = await send(`${BASE_URL}/api/token`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify({ username: USERNAME, password: PASSWORD, windowsAuthentication: WINDOWS_AUTH }),
  });
  if (!resp.ok) throw new Error(`Helios login failed - ${errorText(resp.status, data, text)}`);
  if (!data?.token) throw new Error("Helios login failed - POST /api/token returned no token");
  _token = data.token;
  return _token;
}

async function api(path, { method = "GET", params = {}, body = null } = {}) {
  config();
  const qs = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null && v !== "") qs.set(k, String(v));
  const query = qs.toString();
  const url = `${BASE_URL}${path}${query ? `?${query}` : ""}`;
  for (let attempt = 0; attempt < 2; attempt++) {
    const token = _token || (await login());
    const headers = { Authorization: `Bearer ${token}`, Accept: "application/json" };
    if (body) headers["Content-Type"] = "application/json";
    const { resp, data, text } = await send(url, { method, headers, body: body ? JSON.stringify(body) : undefined });
    // Token expired (session timeout): log in again once.
    if (resp.status === 401 && attempt === 0) { _token = null; continue; }
    if (!resp.ok) throw new Error(errorText(resp.status, data, text));
    return data;
  }
  throw new Error("Helios API 401: unauthorized after a fresh login");
}

const db = () => encodeURIComponent(DATABASE);

/** N'...' Unicode string literal with '' doubling, per the filter grammar. */
const str = (v) => `N'${String(v).replace(/'/g, "''")}'`;

function int(value, what) {
  const s = String(value).trim();
  if (!/^\d+$/.test(s)) throw new Error(`Helios: ${what} must be a numeric Helios ID, got ${value}`);
  return s;
}

function top(limit, fallback) {
  const n = parseInt(limit ?? fallback, 10);
  if (!Number.isInteger(n) || n < 1) throw new Error(`Helios: limit must be a positive integer, got ${limit}`);
  return Math.min(n, MAX_TOP);
}

async function browse(ident, { select, filter, orderby, limit } = {}) {
  const data = await api(`/api/v1/browses/data/${db()}/${ident}`, {
    params: { select: select.join(","), filter, orderby, top: limit },
  });
  return (data?.rows || []).map((r) => r?.row ?? r ?? {});
}

const v = (row, col) => (row[col] === undefined ? null : row[col]);

/** CisloOrg -> Nazev for the organisations referenced by a result page. */
async function orgNames(numbers) {
  const uniq = [...new Set(numbers.filter((n) => n !== null && n !== undefined).map(String))]
    .filter((n) => /^\d+$/.test(n));
  if (!uniq.length) return {};
  const rows = await browse(BROWSE.organisations, {
    select: ["TabCisOrg.CisloOrg", "TabCisOrg.Nazev"],
    filter: `TabCisOrg.CisloOrg IN (${uniq.join(", ")})`,
    limit: uniq.length,
  });
  return Object.fromEntries(rows.map((r) => [String(r["TabCisOrg.CisloOrg"]), r["TabCisOrg.Nazev"]]));
}

export async function get_contacts(query = "", limit = 20) {
  const rows = await browse(BROWSE.organisations, {
    select: [
      "TabCisOrg.ID", "TabCisOrg.CisloOrg", "TabCisOrg.Nazev", "TabCisOrg.ICO",
      "TabCisOrg.DIC", "TabCisOrg.Misto",
    ],
    filter: query
      ? `(TabCisOrg.Nazev LIKE ${str(`%${query}%`)} OR TabCisOrg.ICO = ${str(query)})`
      : undefined,
    orderby: "TabCisOrg.Nazev",
    limit: top(limit, 20),
  });
  return rows.map((c) => ({
    id: v(c, "TabCisOrg.ID"),
    number: v(c, "TabCisOrg.CisloOrg"),
    name: v(c, "TabCisOrg.Nazev"),
    ico: v(c, "TabCisOrg.ICO") || null,
    dic: v(c, "TabCisOrg.DIC") || null,
    // E-mail is not a column of TabCisOrg; it lives in the Kontakty browse.
    email: null,
    city: v(c, "TabCisOrg.Misto") || null,
  }));
}

// Invoice status is derived from documented TabDokladyZbozi dates: realisation
// (DatRealizace), payment (DatUhrady, "U vydaných faktur datum úhrady") and due
// date (Splatnost).
const INVOICE_STATUS_FILTER = {
  draft: "TabDokladyZbozi.DatRealizace IS NULL",
  issued:
    "TabDokladyZbozi.DatRealizace IS NOT NULL AND TabDokladyZbozi.DatUhrady IS NULL"
    + " AND (TabDokladyZbozi.Splatnost IS NULL OR TabDokladyZbozi.Splatnost >= GETDATE())",
  paid: "TabDokladyZbozi.DatUhrady IS NOT NULL",
  overdue:
    "TabDokladyZbozi.DatRealizace IS NOT NULL AND TabDokladyZbozi.DatUhrady IS NULL"
    + " AND TabDokladyZbozi.Splatnost < GETDATE()",
};

function invoiceStatus(row, now = new Date()) {
  if (v(row, "TabDokladyZbozi.DatUhrady")) return "paid";
  if (!v(row, "TabDokladyZbozi.DatRealizace")) return "draft";
  const due = v(row, "TabDokladyZbozi.Splatnost");
  if (due && new Date(due) < now) return "overdue";
  return "issued";
}

export async function get_invoices(contact_id = "", status = "", limit = 20) {
  const filters = [];
  if (status) {
    const f = INVOICE_STATUS_FILTER[String(status).toLowerCase()];
    if (!f) throw new Error(`Helios: status must be one of ${Object.keys(INVOICE_STATUS_FILTER).join(", ")}`);
    filters.push(`(${f})`);
  }
  if (contact_id) {
    // Invoices reference the organisation by its number (CisloOrg); the contact
    // id from get_contacts is the record ID, so look the number up first.
    const org = await api(`/api/v1/browses/data/${db()}/${BROWSE.organisations}/${int(contact_id, "contact_id")}`, {
      params: { select: "TabCisOrg.CisloOrg" },
    });
    const number = (org?.row ?? org ?? {})["TabCisOrg.CisloOrg"];
    if (number === undefined || number === null) throw new Error(`Helios: contact ${contact_id} has no organisation number`);
    filters.push(`TabDokladyZbozi.CisloOrg = ${int(number, "organisation number")}`);
  }
  const rows = await browse(BROWSE.issuedInvoices, {
    select: [
      "TabDokladyZbozi.ID", "TabDokladyZbozi.ParovaciZnak", "TabDokladyZbozi.CisloOrg",
      "TabDokladyZbozi.SumaKcPoZao", "TabDokladyZbozi.SumaValPoZao", "TabDokladyZbozi.Mena",
      "TabDokladyZbozi.DatPovinnostiFa", "TabDokladyZbozi.Splatnost",
      "TabDokladyZbozi.DatUhrady", "TabDokladyZbozi.DatRealizace",
    ],
    filter: filters.length ? filters.join(" AND ") : undefined,
    limit: top(limit, 20),
  });
  const names = await orgNames(rows.map((r) => r["TabDokladyZbozi.CisloOrg"]));
  return rows.map((inv) => ({
    id: v(inv, "TabDokladyZbozi.ID"),
    number: v(inv, "TabDokladyZbozi.ParovaciZnak"),
    contact: names[String(inv["TabDokladyZbozi.CisloOrg"])] ?? null,
    contact_number: v(inv, "TabDokladyZbozi.CisloOrg"),
    total: v(inv, "TabDokladyZbozi.SumaKcPoZao"),
    total_document_currency: v(inv, "TabDokladyZbozi.SumaValPoZao"),
    currency: v(inv, "TabDokladyZbozi.Mena") || null,
    status: invoiceStatus(inv),
    issued_on: v(inv, "TabDokladyZbozi.DatPovinnostiFa"),
    due_on: v(inv, "TabDokladyZbozi.Splatnost"),
  }));
}

const isoDate = (d) => d.toISOString().slice(0, 10);

/**
 * Create an issued invoice through the Invoices API. Items are free-text
 * items ("freeItem"); currencyAmount is the line total WITHOUT VAT in the
 * document currency, so unit_price is read as a net price. vat_rate (number,
 * e.g. 21) is passed through when given.
 */
export async function create_invoice(contact_id, items = [], due_days = 14, document_type = "") {
  const list = typeof items === "string" ? JSON.parse(items) : items;
  const series = document_type || DEFAULT_SERIES;
  if (!series) {
    throw new Error(
      "Helios: an issued invoice needs its document series (documentType). Pass document_type "
        + "or set TOOL_HELIOS_INVOICE_SERIES",
    );
  }
  if (!Array.isArray(list) || list.length === 0) throw new Error("Helios: at least one invoice item is required");
  const today = new Date();
  const due = new Date(today.getTime() + parseInt(due_days, 10) * 86400000);
  const body = {
    documentType: String(series),
    transactionDate: isoDate(today),
    issueDate: isoDate(today),
    dueDate: isoDate(due),
    customer: { customerId: Number(int(contact_id, "contact_id")) },
    items: list.map((i) => {
      const qty = i.quantity === undefined || i.quantity === null ? 1 : Number(i.quantity);
      const price = Number(i.unit_price);
      if (!Number.isFinite(qty) || !Number.isFinite(price)) {
        throw new Error("Helios: every item needs a numeric unit_price (and quantity, default 1)");
      }
      const item = {
        description: String(i.description ?? ""),
        descriptionType: "freeItem",
        quantity: qty,
        currencyAmount: Math.round(qty * price * 100) / 100,
      };
      if (i.vat_rate !== undefined && i.vat_rate !== null) item.vatRate = Number(i.vat_rate);
      return item;
    }),
  };
  const created = await api(`/api/v1/invoices/issued/${db()}`, { method: "POST", body });
  const id = created?.invoiceId;
  if (id === undefined || id === null) throw new Error("Helios: invoice created but no invoiceId returned");
  const detail = await api(`/api/v1/invoices/issued/${db()}/${encodeURIComponent(id)}`);
  const inv = detail?.invoices?.[0] ?? {};
  const out = { id, number: inv.documentNo ?? null, total: inv.currencyAmountTaxInclusive ?? null };
  if (Array.isArray(created.warnings) && created.warnings.length) out.warnings = created.warnings;
  return out;
}

export async function get_orders(status = "", limit = 20) {
  const rows = await browse(BROWSE.receivedOrders, {
    select: [
      "TabDosleObjH02.ID", "TabDosleObjH02.Rada", "TabDosleObjH02.Cislo",
      "TabDosleObjH02.CisloOrg", "TabDosleObjH02.SumaKcPoZao", "TabDosleObjH02.Mena",
      "TabDosleObjH02.Stav", "TabDosleObjH02.Splneno", "TabDosleObjH02.DatumPripadu",
    ],
    // Stav is a code from the user-defined order-status list (browse 1004).
    filter: status ? `TabDosleObjH02.Stav = ${str(status)}` : undefined,
    limit: top(limit, 20),
  });
  const names = await orgNames(rows.map((r) => r["TabDosleObjH02.CisloOrg"]));
  return rows.map((o) => ({
    id: v(o, "TabDosleObjH02.ID"),
    number: v(o, "TabDosleObjH02.Cislo"),
    series: v(o, "TabDosleObjH02.Rada"),
    contact: names[String(o["TabDosleObjH02.CisloOrg"])] ?? null,
    total: v(o, "TabDosleObjH02.SumaKcPoZao"),
    currency: v(o, "TabDosleObjH02.Mena") || null,
    status: v(o, "TabDosleObjH02.Stav") || null,
    fulfilled: v(o, "TabDosleObjH02.Splneno"),
    created_on: v(o, "TabDosleObjH02.DatumPripadu"),
  }));
}

const CARD_COLUMNS = [
  "TabKmenZbozi.ID", "TabKmenZbozi.SkupZbo", "TabKmenZbozi.RegCis",
  "TabKmenZbozi.Nazev1", "TabKmenZbozi.MJEvidence",
];

/** Stock levels (Stav skladu) joined to their stock cards (Kmenové karty). */
export async function get_stock(product_code = "", warehouse_id = "", limit = 100) {
  const n = top(limit, 100);
  let cards = null;
  const filters = [];
  if (product_code) {
    cards = await browse(BROWSE.stockCards, {
      select: CARD_COLUMNS,
      filter: `TabKmenZbozi.RegCis = ${str(product_code)}`,
      limit: MAX_TOP,
    });
    if (!cards.length) return [];
    filters.push(`TabStavSkladu.IDKmenZbozi IN (${cards.map((c) => int(c["TabKmenZbozi.ID"], "card ID")).join(", ")})`);
  }
  if (warehouse_id) filters.push(`TabStavSkladu.IDSklad = ${str(warehouse_id)}`);
  const stock = await browse(BROWSE.stock, {
    select: [
      "TabStavSkladu.ID", "TabStavSkladu.IDKmenZbozi", "TabStavSkladu.IDSklad",
      "TabStavSkladu.Mnozstvi", "TabStavSkladu.MnozstviDispo",
    ],
    filter: filters.length ? filters.join(" AND ") : undefined,
    limit: n,
  });
  if (!cards) {
    const ids = [...new Set(stock.map((s) => s["TabStavSkladu.IDKmenZbozi"]).filter((x) => x !== null && x !== undefined))];
    cards = ids.length
      ? await browse(BROWSE.stockCards, {
        select: CARD_COLUMNS,
        filter: `TabKmenZbozi.ID IN (${ids.map((x) => int(x, "card ID")).join(", ")})`,
        limit: ids.length,
      })
      : [];
  }
  const byId = Object.fromEntries(cards.map((c) => [String(c["TabKmenZbozi.ID"]), c]));
  return stock.map((s) => {
    const card = byId[String(s["TabStavSkladu.IDKmenZbozi"])] || {};
    return {
      product_code: v(card, "TabKmenZbozi.RegCis"),
      product_group: v(card, "TabKmenZbozi.SkupZbo"),
      product_name: v(card, "TabKmenZbozi.Nazev1"),
      warehouse: v(s, "TabStavSkladu.IDSklad"),
      quantity: v(s, "TabStavSkladu.Mnozstvi"),
      available: v(s, "TabStavSkladu.MnozstviDispo"),
      unit: v(card, "TabKmenZbozi.MJEvidence"),
    };
  });
}

// CLI dispatch
if (process.argv[1]?.endsWith("helios.mjs")) {
  const [fn, ...args] = process.argv.slice(2);
  const dispatch = { get_contacts, get_invoices, create_invoice, get_orders, get_stock };
  if (!dispatch[fn]) {
    console.error(
      `Usage: node helios.mjs <${Object.keys(dispatch).join("|")}> [args...]`,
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
