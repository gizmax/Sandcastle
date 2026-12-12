/**
 * SAP S/4HANA connector - business partners, sales orders, and materials.
 * Dual-mode: importable functions + CLI dispatch.
 *
 * Credentials (chosen by which variables are set):
 *   - Real S/4HANA Cloud tenant: TOOL_SAP_BASE_URL (the API URL of the
 *     communication arrangement, e.g. https://<tenant>-api.s4hana.cloud.sap)
 *     + TOOL_SAP_USERNAME + TOOL_SAP_PASSWORD of the communication user,
 *     sent as HTTP Basic. Inbound communication users authenticate with
 *     "User Name and Password" set on the communication system.
 *     https://developers.sap.com/tutorials/abap-environment-business-partner-basic-auth.html
 *   - SAP Business Accelerator Hub sandbox: TOOL_SAP_BASE_URL + TOOL_SAP_API_KEY,
 *     sent as the sandbox's `APIKey` header. Real tenants do not accept it.
 * Writes fetch an X-CSRF-Token first (GET with "X-CSRF-Token: Fetch") and
 * replay it with the session cookies; if the server issues none (some
 * communication-user setups), the write is sent without one.
 */

const SAP_BASE_URL = (process.env.TOOL_SAP_BASE_URL || "").replace(/\/+$/, "");
const API_KEY = process.env.TOOL_SAP_API_KEY || "";
const USERNAME = process.env.TOOL_SAP_USERNAME || "";
const PASSWORD = process.env.TOOL_SAP_PASSWORD || "";
const BASE = `${SAP_BASE_URL}/sap/opu/odata/sap`;

function authHeaders() {
  if (!SAP_BASE_URL || (!(USERNAME && PASSWORD) && !API_KEY)) {
    throw new Error(
      "SAP is not configured: set TOOL_SAP_BASE_URL and either TOOL_SAP_USERNAME + " +
        "TOOL_SAP_PASSWORD (communication user) or TOOL_SAP_API_KEY (API Hub sandbox)",
    );
  }
  if (USERNAME && PASSWORD) {
    return { "Authorization": `Basic ${Buffer.from(`${USERNAME}:${PASSWORD}`).toString("base64")}` };
  }
  return { "APIKey": API_KEY };
}

/** OData V2 string literal: single quotes are doubled. */
export function odataString(value) {
  return `'${String(value).replace(/'/g, "''")}'`;
}

function cookiesFrom(resp) {
  const list = typeof resp.headers.getSetCookie === "function"
    ? resp.headers.getSetCookie()
    : (resp.headers.get("set-cookie") ? [resp.headers.get("set-cookie")] : []);
  return list.map((c) => c.split(";")[0]).filter(Boolean).join("; ");
}

async function fetchCsrf(servicePath) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 30000);
  try {
    const resp = await fetch(`${BASE}${servicePath}/`, {
      method: "GET",
      headers: { ...authHeaders(), "X-CSRF-Token": "Fetch", "Accept": "application/json" },
      signal: controller.signal,
    });
    await resp.text().catch(() => "");
    if (!resp.ok) {
      throw new Error(`SAP CSRF token fetch ${resp.status}`);
    }
    return { token: resp.headers.get("x-csrf-token"), cookie: cookiesFrom(resp) };
  } finally {
    clearTimeout(timer);
  }
}

async function api(path, method = "GET", body = null) {
  const headers = {
    ...authHeaders(),
    "Accept": "application/json",
    "Content-Type": "application/json",
  };
  if (method !== "GET") {
    const service = path.split("/").slice(0, 2).join("/"); // "/API_SALES_ORDER_SRV"
    const { token, cookie } = await fetchCsrf(service);
    if (token && token.toLowerCase() !== "required") headers["X-CSRF-Token"] = token;
    if (cookie) headers["Cookie"] = cookie;
  }
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 30000);
  const opts = { method, headers, signal: controller.signal };
  if (body) opts.body = JSON.stringify(body);
  try {
    const resp = await fetch(`${BASE}${path}`, opts);
    if (!resp.ok) {
      const text = await resp.text();
      throw new Error(`SAP API ${resp.status}: ${text.slice(0, 500)}`);
    }
    return resp.json();
  } finally {
    clearTimeout(timer);
  }
}

export async function get_business_partners(query = "", limit = 20) {
  let path = `/API_BUSINESS_PARTNER/A_BusinessPartner?$top=${limit}&$format=json`;
  if (query) {
    path += `&$filter=${encodeURIComponent(`substringof(${odataString(query)},BusinessPartnerFullName)`)}`;
  }
  const data = await api(path);
  return (data.d?.results || []).map(bp => ({
    id: bp.BusinessPartner,
    name: bp.BusinessPartnerFullName,
    category: bp.BusinessPartnerCategory,
  }));
}

export async function get_sales_orders(customer_id = "", status = "", limit = 20) {
  let path = `/API_SALES_ORDER_SRV/A_SalesOrder?$top=${limit}&$format=json`;
  const filters = [];
  if (customer_id) filters.push(`SoldToParty eq ${odataString(customer_id)}`);
  if (status) filters.push(`OverallSDProcessStatus eq ${odataString(status)}`);
  if (filters.length) path += `&$filter=${encodeURIComponent(filters.join(" and "))}`;
  const data = await api(path);
  return (data.d?.results || []).map(so => ({
    id: so.SalesOrder,
    customer: so.SoldToParty,
    date: so.SalesOrderDate,
    status: so.OverallSDProcessStatus,
    amount: so.TotalNetAmount,
    currency: so.TransactionCurrency,
  }));
}

export async function create_sales_order(customer_id, items = []) {
  const body = {
    SoldToParty: customer_id,
    SalesOrderType: "OR",
    to_Item: {
      results: items.map(i => ({
        Material: i.material,
        RequestedQuantity: String(i.quantity || 1),
      })),
    },
  };
  const data = await api("/API_SALES_ORDER_SRV/A_SalesOrder", "POST", body);
  return { id: data.d.SalesOrder, customer: data.d.SoldToParty };
}

export async function get_material(material_id) {
  const data = await api(`/API_PRODUCT_SRV/A_Product(${encodeURIComponent(odataString(material_id))})?$format=json`);
  const d = data.d;
  return {
    id: d.Product,
    description: d.ProductDescription,
    type: d.ProductType,
    group: d.ProductGroup,
  };
}

// CLI dispatch
if (process.argv[1]?.endsWith("sap.mjs")) {
  const [fn, ...args] = process.argv.slice(2);
  const dispatch = { get_business_partners, get_sales_orders, create_sales_order, get_material };
  if (!dispatch[fn]) {
    console.error(`Usage: node sap.mjs <get_business_partners|get_sales_orders|create_sales_order|get_material> [args...]`);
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
