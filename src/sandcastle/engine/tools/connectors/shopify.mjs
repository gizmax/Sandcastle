/**
 * Shopify Admin API connector.
 * Env: TOOL_SHOPIFY_STORE, TOOL_SHOPIFY_ACCESS_TOKEN
 *
 * Products go through the GraphQL Admin API; orders, locations and inventory
 * levels stay on REST Admin. Why the split, per Shopify's current docs:
 *
 * - REST Admin is "a legacy API as of October 1, 2024", and the REST Product
 *   reference says "Listing, creating, updating, and deleting products is
 *   deprecated as of REST API 2024-04" - for every app, not only public ones.
 *   https://shopify.dev/docs/api/admin-rest/latest/resources/product
 * - The REST Order, Location and InventoryLevel references carry only the
 *   general legacy banner: no deprecation of those resources and no removal
 *   date, and 2026-10 still documents orders.json, locations.json and
 *   inventory_levels/set.json. So those calls stay on REST.
 *
 * The product functions keep their names, arguments and REST-style return
 * shapes (snake_case, numeric ids). Fields with no GraphQL equivalent are
 * listed in docs/design/049-connectors.md ("shopify: products on GraphQL").
 */

const STORE = process.env.TOOL_SHOPIFY_STORE;
const TOKEN = process.env.TOOL_SHOPIFY_ACCESS_TOKEN;
// Latest stable Admin API version (released 2026-10-01, supported until
// 2027-10-16). Retired versions do not 404: Shopify silently "falls forward"
// to the oldest supported version, so a stale pin breaks without an error.
// https://shopify.dev/docs/api/usage/versioning
export const API_VERSION = "2026-10";
const base = () => `https://${STORE}.myshopify.com/admin/api/${API_VERSION}`;
// "You can retrieve up to a maximum of 250 resources" per page.
// https://shopify.dev/docs/api/usage/pagination-graphql
export const MAX_PAGE = 250;

async function api(path, options = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 30000);
  const resp = await fetch(`${base()}${path}`, {
    ...options,
    headers: { "X-Shopify-Access-Token": TOKEN, "Content-Type": "application/json", ...options.headers },
    signal: controller.signal,
  });
  clearTimeout(timer);
  if (!resp.ok) {
    const t = await resp.text().catch(() => "");
    throw new Error(`Shopify ${resp.status}: ${t.slice(0, 500)}`);
  }
  return resp.json();
}

/**
 * POST a GraphQL operation. The API "can return a 200 OK response code in
 * cases that would typically produce 4xx or 5xx errors in REST" (e.g.
 * THROTTLED), so top-level `errors` are raised even on HTTP 200.
 * https://shopify.dev/docs/api/admin-graphql
 */
async function gql(query, variables = {}) {
  const data = await api("/graphql.json", {
    method: "POST",
    body: JSON.stringify({ query, variables }),
  });
  if (Array.isArray(data.errors) && data.errors.length) {
    const msg = data.errors
      .map((e) => (e.extensions?.code ? `${e.extensions.code}: ${e.message}` : e.message))
      .join("; ");
    throw new Error(`Shopify GraphQL: ${msg.slice(0, 500)}`);
  }
  return data.data;
}

/** Mutation payload errors: success only when this list is empty. */
function raiseUserErrors(op, payload) {
  const errs = payload?.userErrors || [];
  if (errs.length) {
    const msg = errs
      .map((e) => `${Array.isArray(e.field) ? e.field.join(".") + ": " : ""}${e.message}`)
      .join("; ");
    throw new Error(`Shopify ${op}: ${msg.slice(0, 500)}`);
  }
}

const productGid = (id) => (String(id).startsWith("gid://") ? String(id) : `gid://shopify/Product/${id}`);
// legacyResourceId is an UnsignedInt64 serialised as a string; REST returned
// numbers, and Shopify ids sit well inside Number.MAX_SAFE_INTEGER.
const num = (v) => (v === null || v === undefined ? null : Number(v));
const lower = (v) => (typeof v === "string" ? v.toLowerCase() : v ?? null);

/** Shopify search syntax value: quote anything that is not a bare token. */
function term(value) {
  const s = String(value);
  return /^[A-Za-z0-9_.-]+$/.test(s) ? s : `"${s.replace(/\\/g, "\\\\").replace(/"/g, '\\"')}"`;
}

const PRODUCT_SUMMARY = `
  legacyResourceId title status vendor productType createdAt
  variantsCount { count }
`;

export async function get_products(options = {}) {
  const o = typeof options === "string" ? JSON.parse(options) : options;
  // REST default page was 50, max 250; same here.
  const first = Math.min(Math.max(parseInt(o.limit ?? 50, 10) || 50, 1), MAX_PAGE);
  // Filters documented for the products query `query` argument.
  // https://shopify.dev/docs/api/admin-graphql/2026-10/queries/products
  const filters = [];
  if (o.collection_id) filters.push(`collection_id:${term(o.collection_id)}`);
  if (o.status) filters.push(`status:${term(o.status)}`);
  if (o.vendor) filters.push(`vendor:${term(o.vendor)}`);
  if (o.product_type) filters.push(`product_type:${term(o.product_type)}`);
  const data = await gql(
    `query GetProducts($first: Int!, $query: String) {
      products(first: $first, query: $query) { nodes { ${PRODUCT_SUMMARY} } }
    }`,
    { first, query: filters.length ? filters.join(" AND ") : null },
  );
  return (data.products?.nodes || []).map((p) => ({
    id: num(p.legacyResourceId),
    title: p.title,
    status: lower(p.status),
    vendor: p.vendor,
    product_type: p.productType,
    variants: p.variantsCount?.count ?? 0,
    created_at: p.createdAt,
  }));
}

const PRODUCT_DETAIL = `
  id legacyResourceId title descriptionHtml vendor productType createdAt
  handle updatedAt publishedAt templateSuffix status tags
  options { id name position values }
  variants(first: ${MAX_PAGE}) {
    nodes {
      id legacyResourceId title price sku position inventoryPolicy compareAtPrice
      selectedOptions { name value }
      createdAt updatedAt taxable inventoryQuantity
      barcodes(first: 1) { nodes { value } }
      inventoryItem { legacyResourceId }
    }
  }
  media(first: ${MAX_PAGE}) {
    nodes { ... on MediaImage { id alt image { url altText width height } } }
  }
`;

/** Map a GraphQL Product back to the REST product object this function returned. */
function restProduct(p) {
  const pid = num(p.legacyResourceId);
  const options = p.options || [];
  const variants = (p.variants?.nodes || []).map((v) => {
    const out = {
      id: num(v.legacyResourceId),
      product_id: pid,
      title: v.title,
      price: v.price,
      sku: v.sku ?? null,
      position: v.position,
      inventory_policy: lower(v.inventoryPolicy),
      compare_at_price: v.compareAtPrice ?? null,
      created_at: v.createdAt,
      updated_at: v.updatedAt,
      taxable: v.taxable,
      barcode: v.barcodes?.nodes?.[0]?.value ?? null,
      inventory_item_id: num(v.inventoryItem?.legacyResourceId),
      inventory_quantity: v.inventoryQuantity ?? null,
      admin_graphql_api_id: v.id,
    };
    // REST option1..3 follow the product's option order.
    options.slice(0, 3).forEach((opt, i) => {
      const sel = (v.selectedOptions || []).find((s) => s.name === opt.name);
      out[`option${i + 1}`] = sel ? sel.value : null;
    });
    for (let i = options.length + 1; i <= 3; i++) out[`option${i}`] = null;
    return out;
  });
  const images = (p.media?.nodes || [])
    .filter((m) => m && m.image)
    .map((m, i) => ({
      id: m.id,
      product_id: pid,
      position: i + 1,
      alt: m.image.altText ?? m.alt ?? null,
      width: m.image.width ?? null,
      height: m.image.height ?? null,
      src: m.image.url,
    }));
  return {
    id: pid,
    title: p.title,
    body_html: p.descriptionHtml,
    vendor: p.vendor,
    product_type: p.productType,
    created_at: p.createdAt,
    handle: p.handle,
    updated_at: p.updatedAt,
    published_at: p.publishedAt ?? null,
    template_suffix: p.templateSuffix ?? null,
    status: lower(p.status),
    tags: (p.tags || []).join(", "),
    admin_graphql_api_id: p.id,
    variants,
    options: options.map((opt) => ({
      id: opt.id,
      product_id: pid,
      name: opt.name,
      position: opt.position,
      values: opt.values,
    })),
    images,
    image: images[0] ?? null,
  };
}

export async function get_product(productId) {
  const data = await gql(
    `query GetProduct($id: ID!) { product(id: $id) { ${PRODUCT_DETAIL} } }`,
    { id: productGid(productId) },
  );
  // REST answered 404 for an unknown id; keep failing rather than returning null.
  if (!data.product) throw new Error(`Shopify 404: product ${productId} not found`);
  return restProduct(data.product);
}

export async function get_orders(options = {}) {
  const o = typeof options === "string" ? JSON.parse(options) : options;
  const params = new URLSearchParams();
  if (o.status) params.set("status", o.status);
  if (o.created_at_min) params.set("created_at_min", o.created_at_min);
  if (o.limit) params.set("limit", o.limit);
  const qs = params.toString();
  const data = await api(`/orders.json${qs ? "?" + qs : ""}`);
  return data.orders.map((o) => ({ id: o.id, name: o.name, email: o.email, total_price: o.total_price, financial_status: o.financial_status, fulfillment_status: o.fulfillment_status, created_at: o.created_at }));
}

export async function get_order(orderId) {
  const data = await api(`/orders/${orderId}.json`);
  return data.order;
}

// REST product input fields that map onto ProductCreateInput / variant input.
const PRODUCT_FIELDS = new Set([
  "title", "body_html", "vendor", "product_type", "tags", "status", "handle",
  "template_suffix", "options", "variants",
]);
const VARIANT_FIELDS = new Set([
  "price", "compare_at_price", "sku", "barcode", "taxable", "inventory_policy",
  "option1", "option2", "option3",
]);

function variantInput(v, optionNames) {
  const out = {};
  if (v.price !== undefined) out.price = String(v.price);
  if (v.compare_at_price !== undefined && v.compare_at_price !== null) {
    out.compareAtPrice = String(v.compare_at_price);
  }
  if (v.taxable !== undefined) out.taxable = Boolean(v.taxable);
  if (v.inventory_policy) out.inventoryPolicy = String(v.inventory_policy).toUpperCase();
  if (v.sku !== undefined) out.inventoryItem = { sku: String(v.sku) };
  // `barcode` is deprecated on the input; `barcodes` replaces it.
  if (v.barcode) out.barcodes = [{ value: String(v.barcode) }];
  const values = optionNames
    .map((name, i) => [name, v[`option${i + 1}`]])
    .filter(([, value]) => value !== undefined && value !== null && value !== "")
    .map(([name, value]) => ({ optionName: name, name: String(value) }));
  if (values.length) out.optionValues = values;
  return out;
}

/**
 * Create a product from the REST-style `product` input this function always
 * took. productCreate "only supports creating a product with its initial
 * product variant", so variants go through productVariantsBulkCreate with
 * REMOVE_STANDALONE_VARIANT (the auto-created variant is replaced), or - for a
 * single variant on a product without options - productVariantsBulkUpdate of
 * that initial variant.
 */
export async function create_product(data) {
  const d = typeof data === "string" ? JSON.parse(data) : data;
  if (!d || typeof d !== "object" || !d.title) throw new Error("Shopify create_product: title is required");
  const warnings = [];
  for (const k of Object.keys(d)) {
    if (!PRODUCT_FIELDS.has(k)) warnings.push(`ignored product field '${k}' (no GraphQL mapping)`);
  }
  const variants = Array.isArray(d.variants) ? d.variants : [];
  for (const v of variants) {
    for (const k of Object.keys(v || {})) {
      if (!VARIANT_FIELDS.has(k)) warnings.push(`ignored variant field '${k}' (no GraphQL mapping)`);
    }
  }

  // Option names: REST `options[].name`, in order. Values: given, or collected
  // from the variants' option1..3 in order of first appearance.
  const restOptions = Array.isArray(d.options) ? d.options.slice(0, 3) : [];
  const optionNames = restOptions.map((o) => (typeof o === "string" ? o : o.name));
  const usesOptionValues = variants.some((v) => v && (v.option1 || v.option2 || v.option3));
  if (usesOptionValues && optionNames.length === 0) {
    throw new Error(
      "Shopify create_product: variants carry option1..3 values but no options[] names them; "
        + "pass options: [{name: 'Size'}, ...]",
    );
  }
  if (!usesOptionValues && variants.length > 1) {
    throw new Error("Shopify create_product: several variants need option1..3 values to tell them apart");
  }
  const productOptions = optionNames.map((name, i) => {
    const given = typeof restOptions[i] === "object" && Array.isArray(restOptions[i].values)
      ? restOptions[i].values.map(String) : [];
    const seen = [...given];
    for (const v of variants) {
      const val = v?.[`option${i + 1}`];
      if (val !== undefined && val !== null && val !== "" && !seen.includes(String(val))) seen.push(String(val));
    }
    return { name, values: seen.map((value) => ({ name: value })) };
  });

  const product = { title: d.title };
  if (d.body_html !== undefined) product.descriptionHtml = d.body_html;
  if (d.vendor !== undefined) product.vendor = d.vendor;
  if (d.product_type !== undefined) product.productType = d.product_type;
  if (d.handle !== undefined) product.handle = d.handle;
  if (d.template_suffix !== undefined) product.templateSuffix = d.template_suffix;
  if (d.status) product.status = String(d.status).toUpperCase();
  if (d.tags !== undefined) {
    product.tags = Array.isArray(d.tags)
      ? d.tags.map(String)
      : String(d.tags).split(",").map((t) => t.trim()).filter(Boolean);
  }
  if (productOptions.length) product.productOptions = productOptions;

  const created = await gql(
    `mutation CreateProduct($product: ProductCreateInput!) {
      productCreate(product: $product) {
        product { id legacyResourceId title handle variants(first: 1) { nodes { id } } }
        userErrors { field message }
      }
    }`,
    { product },
  );
  raiseUserErrors("productCreate", created.productCreate);
  const p = created.productCreate.product;

  if (variants.length) {
    // Top-level errors can follow a saved change, so say what exists already.
    const where = `product ${p.legacyResourceId} was created`;
    try {
      if (usesOptionValues) {
        const res = await gql(
          `mutation CreateVariants($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
            productVariantsBulkCreate(productId: $productId, variants: $variants, strategy: REMOVE_STANDALONE_VARIANT) {
              productVariants { id }
              userErrors { field message }
            }
          }`,
          { productId: p.id, variants: variants.map((v) => variantInput(v, optionNames)) },
        );
        raiseUserErrors("productVariantsBulkCreate", res.productVariantsBulkCreate);
      } else {
        const res = await gql(
          `mutation UpdateVariant($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
            productVariantsBulkUpdate(productId: $productId, variants: $variants) {
              productVariants { id }
              userErrors { field message }
            }
          }`,
          {
            productId: p.id,
            variants: [{ id: p.variants.nodes[0].id, ...variantInput(variants[0], []) }],
          },
        );
        raiseUserErrors("productVariantsBulkUpdate", res.productVariantsBulkUpdate);
      }
    } catch (err) {
      throw new Error(`${err.message} (${where}; its variants were not set)`);
    }
  }

  const out = { id: num(p.legacyResourceId), title: p.title, handle: p.handle };
  if (warnings.length) out.warnings = warnings;
  return out;
}

export async function update_inventory(inventoryItemId, quantity) {
  const qty = typeof quantity === "string" ? parseInt(quantity, 10) : quantity;
  const locations = await api("/locations.json");
  const locationId = locations.locations[0]?.id;
  if (!locationId) throw new Error("No location found");
  const result = await api("/inventory_levels/set.json", {
    method: "POST",
    body: JSON.stringify({ location_id: locationId, inventory_item_id: inventoryItemId, available: qty }),
  });
  return result.inventory_level;
}

const funcs = { get_products, get_product, get_orders, get_order, create_product, update_inventory };
const [,, fn, ...args] = process.argv;
if (fn) {
  const f = funcs[fn];
  if (!f) { console.error(`Unknown: ${fn}. Available: ${Object.keys(funcs).join(", ")}`); process.exit(1); }
  const parsed = args.map((a) => { try { return JSON.parse(a); } catch { return a; } });
  f(...parsed).then((r) => console.log(JSON.stringify(r, null, 2))).catch((e) => { console.error(e.message); process.exit(1); });
}
