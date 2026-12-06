/**
 * Keyless, BEST-EFFORT web search + clean content extraction. No API key required.
 *
 *   search:  Jina Reader (https://r.jina.ai, keyless) renders a DuckDuckGo SERP
 *            server-side - this bypasses the bot-blocks that hit a direct scrape -
 *            we parse the organic results, then Jina Reader pulls clean Markdown
 *            for the top hits. If TOOL_JINA_API_KEY is set, upgrade to s.jina.ai
 *            (one-shot). Output shape mirrors tavily.mjs exactly (drop-in swap).
 *   extract: Jina Reader (keyless).
 *
 * THERE IS NO CONTRACT behind the keyless search path. html.duckduckgo.com is an
 * undocumented HTML page, and the parser below depends on how Jina Reader
 * happens to render it as Markdown. DuckDuckGo can serve a CAPTCHA/anomaly page,
 * change its markup, or Jina can rate-limit the keyless reader (20 requests per
 * minute, https://jina.ai/reader). Every one of those must surface as an error
 * that says so - never as an empty result list that reads like "nothing found".
 * Callers that need a supported search API should use the `tavily`, `exa` or
 * `firecrawl` connectors (docs/design/049-connectors.md).
 *
 * Credentials: NONE required. TOOL_JINA_API_KEY is OPTIONAL (higher quality + limits).
 */

const JINA_KEY = process.env.TOOL_JINA_API_KEY || "";
const JINA_READER = "https://r.jina.ai";
const JINA_SEARCH = "https://s.jina.ai";
const SERP_URL = "https://html.duckduckgo.com/html/?q="; // read THROUGH the keyless reader
const UA = "Mozilla/5.0 (compatible; SandcastleBot/1.0)";
const TIMEOUT = 45_000;
const EXTRACT_TOP_N = 5;
const SUPPORTED =
  "For a supported search API configure the tavily, exa or firecrawl connector instead.";

/** An error that carries a stable code prefix so workflows can tell causes apart. */
function fail(code, message) {
  return new Error(`${code}: websearch: ${message}`);
}

function makeSignal() {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), TIMEOUT);
  return { signal: controller.signal, clear: () => clearTimeout(timer) };
}

function jinaAuth() {
  return JINA_KEY ? { Authorization: `Bearer ${JINA_KEY}` } : {};
}

/** GET a URL through the keyless Jina Reader and return its { title, url, content }. */
async function readerGet(target) {
  const { signal, clear } = makeSignal();
  try {
    const resp = await fetch(`${JINA_READER}/${target}`, {
      method: "GET",
      signal,
      headers: { Accept: "application/json", "User-Agent": UA, ...jinaAuth() },
    });
    if (!resp.ok) {
      if (resp.status === 429) {
        throw fail(
          "RATE_LIMIT",
          "Jina Reader rate-limited the request (HTTP 429; the keyless reader allows " +
            "20 requests per minute). This is not an empty result. Add a free " +
            "TOOL_JINA_API_KEY to raise the limit. " + SUPPORTED,
        );
      }
      if (resp.status === 402) {
        throw fail(
          "RATE_LIMIT",
          "Jina Reader refused the request for lack of balance (HTTP 402). " +
            "This is not an empty result. " + SUPPORTED,
        );
      }
      const text = await resp.text().catch(() => "");
      throw fail("READER_ERROR", `Jina Reader returned HTTP ${resp.status}: ${text.slice(0, 200)}`);
    }
    let data;
    try {
      data = await resp.json();
    } catch {
      throw fail("READER_ERROR", "Jina Reader returned a body that is not JSON.");
    }
    return data?.data ?? data;
  } finally {
    clear();
  }
}

/**
 * Parse the Reader's Markdown of a DuckDuckGo SERP into organic results.
 * Returns { hits, blocks }: `blocks` is how many result-shaped headings the page
 * had at all, so the caller can tell "page had results we filtered out" from
 * "page did not look like a results page".
 */
function parseSerp(markdown, max) {
  const blocks = (markdown || "").split(/\n##\s+/).slice(1); // each: "[title](url)\n snippet..."
  const out = [];
  let linked = 0;
  for (const b of blocks) {
    const m = b.match(/^\[([^\]]*)\]\((https?:\/\/[^)]+)\)/);
    if (!m) continue;
    linked++;
    let url = m[2];
    const uddg = url.match(/[?&]uddg=([^&]+)/);
    if (uddg) {
      try { url = decodeURIComponent(uddg[1]); } catch { /* keep raw */ }
    }
    // Drop ads + DuckDuckGo-internal links; keep organic external results only.
    if (!/^https?:\/\//.test(url) || url.includes("duckduckgo.com") || url.includes("/y.js")) continue;
    const snippet = b
      .slice(m[0].length)
      .replace(/\[[^\]]*\]\([^)]*\)/g, " ")
      .replace(/\s+/g, " ")
      .trim()
      .slice(0, 300);
    out.push({ title: m[1] || url, url, snippet });
    if (out.length >= max) break;
  }
  return { hits: out, blocks: linked };
}

async function jinaRead(url) {
  const doc = await readerGet(url);
  return doc?.content ?? "";
}

/** Web search returning clean, LLM-ready content. Same shape as tavily.search. */
export async function search(query, options = "{}") {
  const opts = typeof options === "string" ? JSON.parse(options) : options;
  const max = opts.max_results || 5;

  // Optional upgrade: keyed Jina returns search + content in one shot. If it
  // fails we fall back to the keyless scrape, but keep the reason so a
  // second failure reports both instead of hiding the first.
  let keyedFailure = "";
  if (JINA_KEY) {
    try {
      const { signal, clear } = makeSignal();
      try {
        const resp = await fetch(`${JINA_SEARCH}/?q=${encodeURIComponent(query)}`, {
          method: "GET",
          signal,
          headers: { Accept: "application/json", ...jinaAuth() },
        });
        if (resp.ok) {
          const data = await resp.json();
          const items = (Array.isArray(data?.data) ? data.data : []).slice(0, max);
          if (items.length) {
            return {
              answer: null,
              results: items.map((r) => ({
                title: r.title ?? r.url ?? "",
                url: r.url,
                content: r.content ?? r.description ?? "",
                score: null,
                published_date: r.date ?? null,
              })),
              query,
            };
          }
          keyedFailure = "s.jina.ai returned no results";
        } else {
          keyedFailure = `s.jina.ai returned HTTP ${resp.status}`;
        }
      } finally {
        clear();
      }
    } catch (err) {
      keyedFailure = `s.jina.ai failed: ${err.message}`;
    }
  }
  const withKeyed = (err) =>
    keyedFailure ? new Error(`${err.message} (keyed search also failed: ${keyedFailure})`) : err;

  // Keyless: read a DuckDuckGo SERP through Jina Reader, then read the top hits.
  let serp;
  try {
    serp = await readerGet(`${SERP_URL}${encodeURIComponent(query)}`);
  } catch (err) {
    throw withKeyed(err);
  }
  const markdown = typeof serp?.content === "string" ? serp.content : "";
  if (!markdown.trim()) {
    throw withKeyed(
      fail(
        "PAGE_SHAPE",
        "Jina Reader returned an empty DuckDuckGo results page, so there is nothing to " +
          "parse. This is not an empty result. " + SUPPORTED,
      ),
    );
  }
  const { hits, blocks } = parseSerp(markdown, max);
  if (hits.length === 0) {
    const title = String(serp?.title ?? "").slice(0, 80);
    throw withKeyed(
      fail(
        "PAGE_SHAPE",
        (blocks === 0
          ? "the DuckDuckGo page had no result blocks in the expected shape"
          : `the DuckDuckGo page had ${blocks} result blocks but none was an organic result`) +
          (title ? ` (page title: "${title}")` : "") +
          ". DuckDuckGo may be serving a CAPTCHA/anomaly page or have changed its " +
          "undocumented HTML; a query with genuinely no matches also ends here, because the " +
          "page has no contract that tells the two apart. " + SUPPORTED,
      ),
    );
  }
  const results = [];
  for (let i = 0; i < hits.length; i++) {
    let content = hits[i].snippet;
    if (i < EXTRACT_TOP_N) {
      try {
        const full = await jinaRead(hits[i].url);
        if (full) content = full;
      } catch { /* keep snippet */ }
    }
    results.push({ title: hits[i].title, url: hits[i].url, content, score: null, published_date: null });
  }
  return { answer: null, results, query };
}

/** Extract clean content for one or more URLs (keyless). Same shape as tavily.extract. */
export async function extract(urls) {
  const urlList = typeof urls === "string" ? JSON.parse(urls) : urls;
  const list = Array.isArray(urlList) ? urlList : [urlList];
  const results = [];
  const failed = [];
  for (const url of list) {
    try {
      const raw = await jinaRead(url);
      // An empty page is a failed read (blocked, JS-only, or reader trouble),
      // not a page whose content is the empty string.
      if (!String(raw).trim()) failed.push({ url, error: "Jina Reader returned no content" });
      else results.push({ url, raw_content: raw });
    } catch (err) {
      failed.push({ url, error: err.message });
    }
  }
  return { results, failed };
}

// CLI dispatch
if (process.argv[1]?.endsWith("websearch.mjs")) {
  const [fn, ...args] = process.argv.slice(2);
  const dispatch = { search, extract };
  if (!dispatch[fn]) {
    console.error(`Usage: node websearch.mjs <${Object.keys(dispatch).join("|")}> [args...]`);
    process.exit(1);
  }
  try {
    console.log(JSON.stringify(await dispatch[fn](...args), null, 2));
  } catch (err) {
    console.error(`Error: ${err.message}`);
    process.exit(1);
  }
}
