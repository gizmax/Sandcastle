/**
 * Snowflake connector - execute SQL queries via Snowflake SQL REST API.
 * Dual-mode: importable functions + CLI dispatch.
 *
 * The SQL API does NOT accept HTTP Basic username/password auth. It takes a
 * bearer token whose kind is declared in X-Snowflake-Authorization-Token-Type.
 * Two kinds are supported here:
 *   PAT         - TOOL_SNOWFLAKE_PAT, a programmatic access token, sent as-is
 *   KEYPAIR_JWT - TOOL_SNOWFLAKE_PRIVATE_KEY (PEM), signed locally into a JWT
 *
 * Credentials: TOOL_SNOWFLAKE_ACCOUNT, TOOL_SNOWFLAKE_USERNAME,
 *              TOOL_SNOWFLAKE_WAREHOUSE, and one of
 *              TOOL_SNOWFLAKE_PAT | TOOL_SNOWFLAKE_PRIVATE_KEY
 *              (+ optional TOOL_SNOWFLAKE_PRIVATE_KEY_PASSPHRASE)
 */

import { createHash, createPrivateKey, createPublicKey, sign as cryptoSign } from "node:crypto";

const ACCOUNT = process.env.TOOL_SNOWFLAKE_ACCOUNT || "";
const USERNAME = process.env.TOOL_SNOWFLAKE_USERNAME || "";
const WAREHOUSE = process.env.TOOL_SNOWFLAKE_WAREHOUSE || "";
const PAT = process.env.TOOL_SNOWFLAKE_PAT || "";
const PRIVATE_KEY = process.env.TOOL_SNOWFLAKE_PRIVATE_KEY || "";
const PRIVATE_KEY_PASSPHRASE = process.env.TOOL_SNOWFLAKE_PRIVATE_KEY_PASSPHRASE || "";
const BASE = `https://${ACCOUNT}.snowflakecomputing.com/api/v2`;

// JWT lifetime. Snowflake caps key-pair JWTs at 1 hour.
const JWT_TTL_SECONDS = 3540;

function b64url(buf) {
  return Buffer.from(buf).toString("base64")
    .replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

/**
 * Snowflake's qualified username for JWT claims: ACCOUNT.USER, both uppercased,
 * with any region/cloud suffix stripped from the account identifier.
 */
function qualifiedUsername() {
  const account = ACCOUNT.split(".")[0].toUpperCase();
  return `${account}.${USERNAME.toUpperCase()}`;
}

/**
 * SHA256:<base64> fingerprint of the public key derived from the private key.
 * Must match the fingerprint Snowflake stores for the user's RSA_PUBLIC_KEY.
 */
function publicKeyFingerprint(privateKeyObj) {
  const der = createPublicKey(privateKeyObj).export({ type: "spki", format: "der" });
  return `SHA256:${createHash("sha256").update(der).digest("base64")}`;
}

function buildJwt() {
  let keyObj;
  try {
    keyObj = createPrivateKey(
      PRIVATE_KEY_PASSPHRASE
        ? { key: PRIVATE_KEY, passphrase: PRIVATE_KEY_PASSPHRASE }
        : PRIVATE_KEY,
    );
  } catch (err) {
    throw new Error(`Snowflake private key could not be parsed: ${err.message}`);
  }
  const qual = qualifiedUsername();
  const now = Math.floor(Date.now() / 1000);
  const header = { alg: "RS256", typ: "JWT" };
  const payload = {
    iss: `${qual}.${publicKeyFingerprint(keyObj)}`,
    sub: qual,
    iat: now,
    exp: now + JWT_TTL_SECONDS,
  };
  const signingInput = `${b64url(JSON.stringify(header))}.${b64url(JSON.stringify(payload))}`;
  const signature = cryptoSign("RSA-SHA256", Buffer.from(signingInput), keyObj);
  return `${signingInput}.${b64url(signature)}`;
}

/**
 * Returns [bearerToken, tokenTypeHeaderValue].
 */
function resolveAuth() {
  const missing = [];
  if (!ACCOUNT) missing.push("TOOL_SNOWFLAKE_ACCOUNT");
  if (!USERNAME) missing.push("TOOL_SNOWFLAKE_USERNAME");
  if (missing.length) {
    throw new Error(`Snowflake is not configured: missing ${missing.join(", ")}`);
  }
  if (PAT) return [PAT, "PROGRAMMATIC_ACCESS_TOKEN"];
  if (PRIVATE_KEY) return [buildJwt(), "KEYPAIR_JWT"];
  throw new Error(
    "Snowflake is not configured: set TOOL_SNOWFLAKE_PAT (programmatic access token) "
    + "or TOOL_SNOWFLAKE_PRIVATE_KEY (key-pair auth). The SQL API does not accept "
    + "username/password authentication.",
  );
}

async function api(path, method = "GET", body = null) {
  const [token, tokenType] = resolveAuth();
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 30000);
  const opts = {
    method,
    headers: {
      "Authorization": `Bearer ${token}`,
      "X-Snowflake-Authorization-Token-Type": tokenType,
      "Content-Type": "application/json",
      "Accept": "application/json",
    },
    signal: controller.signal,
  };
  if (body) opts.body = JSON.stringify(body);
  try {
    const resp = await fetch(`${BASE}${path}`, opts);
    if (!resp.ok) {
      const text = await resp.text();
      throw new Error(`Snowflake API ${resp.status}: ${text.slice(0, 500)}`);
    }
    return { status: resp.status, data: await resp.json() };
  } finally {
    clearTimeout(timer);
  }
}

// How long to keep polling an asynchronously-executing statement.
const ASYNC_POLL_ATTEMPTS = 20;
const ASYNC_POLL_INTERVAL_MS = 3000;

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

export async function execute_query(sql, database = "", schema = "", limit = 100) {
  if (!sql || typeof sql !== "string") throw new Error("sql is required");
  const payload = {
    statement: sql,
    timeout: 60,
    warehouse: WAREHOUSE,
  };
  if (database) payload.database = database;
  if (schema) payload.schema = schema;

  let { status, data } = await api("/statements", "POST", payload);

  // 202 means Snowflake is still executing; the body carries a statementHandle
  // to poll. Treating 202 as success silently returns zero rows.
  let attempts = 0;
  while (status === 202) {
    const handle = data.statementHandle || data.statementHandles?.[0];
    if (!handle) {
      throw new Error("Snowflake returned 202 without a statementHandle");
    }
    if (attempts >= ASYNC_POLL_ATTEMPTS) {
      throw new Error(
        `Snowflake statement ${handle} still running after `
        + `${(ASYNC_POLL_ATTEMPTS * ASYNC_POLL_INTERVAL_MS) / 1000}s`,
      );
    }
    attempts++;
    await sleep(ASYNC_POLL_INTERVAL_MS);
    ({ status, data } = await api(`/statements/${encodeURIComponent(handle)}`));
  }

  const columns = data.resultSetMetaData?.rowType?.map((c) => c.name) || [];
  const rows = (data.data || []).slice(0, limit);
  const rowCount = Number(data.resultSetMetaData?.numRows ?? rows.length);

  return { columns, rows, rowCount };
}

/**
 * Quote a SQL identifier. Snowflake identifiers are double-quoted; a literal
 * double quote inside one is escaped by doubling it. Rejecting the character
 * outright is simpler and loses nothing real.
 */
function quoteIdent(value, label) {
  if (!value || typeof value !== "string") {
    throw new Error(`${label} is required`);
  }
  if (value.includes('"') || value.includes("\0")) {
    throw new Error(`Invalid ${label}: '${value.slice(0, 50)}'`);
  }
  return `"${value}"`;
}

export async function list_databases() {
  const result = await execute_query("SHOW DATABASES");
  return result.rows;
}

export async function list_tables(database, schema = "PUBLIC") {
  const target = `${quoteIdent(database, "database")}.${quoteIdent(schema, "schema")}`;
  const result = await execute_query(`SHOW TABLES IN ${target}`);
  return result.rows;
}

export async function describe_table(database, schema = "PUBLIC", table) {
  // schema is optional but sits before table positionally, so a two-argument
  // call means (database, table) and schema falls back to its default.
  if (table === undefined) {
    table = schema;
    schema = "PUBLIC";
  }
  const target = [
    quoteIdent(database, "database"),
    quoteIdent(schema, "schema"),
    quoteIdent(table, "table"),
  ].join(".");
  const result = await execute_query(`DESCRIBE TABLE ${target}`);
  return result.rows;
}

// CLI dispatch
if (process.argv[1]?.endsWith("snowflake.mjs")) {
  const [fn, ...args] = process.argv.slice(2);
  const dispatch = { execute_query, list_databases, list_tables, describe_table };
  if (!dispatch[fn]) {
    console.error(`Usage: node snowflake.mjs <execute_query|list_databases|list_tables|describe_table> [args...]`);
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
