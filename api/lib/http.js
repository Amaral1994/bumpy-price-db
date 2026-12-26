// Shared edge helpers. Rule 10: the read path must stay near-zero CPU -- the free tier
// gives 10 ms and it is not configurable. Nothing here parses or re-serialises a price.

export const CORS = {
  "access-control-allow-origin": "*",
  "access-control-allow-methods": "GET, OPTIONS",
  "access-control-allow-headers": "if-none-match, accept-encoding",
  "access-control-expose-headers":
    "x-first-date, x-last-date, x-rows, x-currency, x-variant, x-source, x-cache, etag, " +
    "x-aliased-from",
};

// Edge TTLs, in seconds. These are the table in docs/API.md; keep them in step.
export const TTL = {
  history: 3600,
  historyClosed: 21600,
  instruments: 3600,
  fx: 3600,
  quotes: 30,
  intraday: 60,
  health: 30,
  // Splits are retroactive and rare: a day-old answer is still right.
  actions: 21600,
};

export class ApiError extends Error {
  constructor(status, code, message) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

export const badRequest = (m) => new ApiError(400, "bad_request", m);
export const notFound = (m) => new ApiError(404, "not_found", m);
export const unsupported = (m) => new ApiError(400, "unsupported_parameter", m);

// Cache-buster. Ignored, but allowed everywhere, because the edge keys on the full URL:
// without an escape hatch, verifying a change means waiting out a 6-hour TTL.
const CACHE_BUSTER = "_";

/**
 * Reject query parameters the endpoint does not implement.
 *
 * Silently ignoring an unknown parameter has produced a wrong number three times in this
 * project -- `mic=` for `exchange=`, a limit that covered no lagging venue, and an
 * `offset=` that returned page 1 while the caller counted it as page 2. Every one was
 * caught in analysis; the next would be caught by the app. A 400 is cheaper than a plot
 * that looks plausible.
 */
export function rejectUnknown(url, allowed, hints = {}) {
  const unknown = [];
  for (const name of url.searchParams.keys()) {
    if (name === CACHE_BUSTER || allowed.includes(name)) continue;
    if (!unknown.includes(name)) unknown.push(name);
  }
  if (!unknown.length) return;
  const hint = unknown.map((n) => hints[n]).find(Boolean);
  throw unsupported(
    `Unsupported parameter${unknown.length > 1 ? "s" : ""}: ${unknown.join(", ")}. ` +
      `This endpoint accepts ${allowed.join(", ")}.` + (hint ? ` ${hint}` : ""),
  );
}

export function errorResponse(err) {
  const status = err instanceof ApiError ? err.status : 503;
  const code = err instanceof ApiError ? err.code : "upstream_unavailable";
  return json({ error: code, message: err.message, status }, { status, ttl: 0 });
}

export function json(body, { status = 200, ttl = 0, headers = {} } = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "content-type": "application/json; charset=utf-8",
      "cache-control": ttl ? `public, max-age=${ttl}` : "no-store",
      ...CORS,
      ...headers,
    },
  });
}

/**
 * Marks a response whose body is **already** compressed.
 *
 * Setting `content-encoding: gzip` alone does not work, and the reason is not obvious:
 * the Workers runtime compresses a response body to match its `content-encoding` header
 * rather than trusting that the body already matches it. Measured 20 Dec 2026 on
 * `/v1/history/MSFT.XNAS`, the default `encodeBody: "automatic"` produced
 *   - `Accept-Encoding: gzip`     -> gzip(stored gzip), 212,444 bytes, header present
 *   - `Accept-Encoding: identity` -> the stored gzip verbatim, header **stripped**
 * so a client that undid transport encoding was left holding gzip bytes either way and
 * `response.text()` returned binary. `encodeBody: "manual"` tells the runtime the body
 * is pre-encoded and to pass the bytes and the header through untouched.
 *
 * The sidecar header exists because `encodeBody` is a `ResponseInit` option, not a
 * property of a `Response`: every re-wrap (`new Response(res.body, res)`) silently drops
 * it, and `withCache` re-wraps twice. Carrying the fact in a header is what survives a
 * round trip through the Cache API. It is stripped before the response leaves the edge.
 */
export const STORED_ENCODING = "x-stored-encoding";

/**
 * Re-wrap a response, restoring pre-encoded status and applying header overrides.
 *
 * Rule 10: this touches headers only. The body is passed through as the same stream.
 */
export function reseal(response, overrides = {}) {
  const headers = new Headers(response.headers);
  for (const [name, value] of Object.entries(overrides)) headers.set(name, value);

  const stored = headers.get(STORED_ENCODING);
  const init = { status: response.status, statusText: response.statusText, headers };
  if (!stored) return new Response(response.body, init);

  headers.set("content-encoding", stored);
  headers.delete(STORED_ENCODING);
  return new Response(response.body, { ...init, encodeBody: "manual" });
}

/**
 * Cache-aside around the Cache API, verified working on *.pages.dev (smoke test,
 * 19 Dec 2026). The key deliberately drops the scheme and host so that moving to a
 * custom domain does not invalidate the whole cache, and keeps the query string
 * normalised so `?b=2&a=1` and `?a=1&b=2` are one entry rather than two.
 */
export function cacheKey(url) {
  const normalised = new URL(url);
  normalised.protocol = "https:";
  normalised.host = "cache.invalid";
  normalised.searchParams.sort();
  return new Request(normalised.toString(), { method: "GET" });
}

export async function withCache(context, ttl, produce) {
  const { request, waitUntil } = context;
  if (!ttl) return reseal(await produce());

  const cache = caches.default;
  const key = cacheKey(request.url);

  const hit = await cache.match(key);
  if (hit) return conditional(request, reseal(hit, { "x-cache": "HIT" }));

  const fresh = await produce();
  if (fresh.status === 200) {
    // clone() before the body is consumed; put() runs after the response is sent.
    waitUntil(cache.put(key, fresh.clone()));
  }
  // clone() above kept the sidecar, so the cached entity can be resealed on a HIT.
  return conditional(request, reseal(fresh, { "x-cache": "MISS" }));
}

/** 304 on a matching ETag: history changes once a day, so this is nearly always free. */
export function conditional(request, response) {
  const etag = response.headers.get("etag");
  const want = request.headers.get("if-none-match");
  if (etag && want && want.split(",").some((t) => t.trim() === etag)) {
    const headers = new Headers(response.headers);
    headers.delete("content-encoding");
    headers.delete("content-length");
    return new Response(null, { status: 304, headers });
  }
  return response;
}

export function requireParam(url, name) {
  const value = url.searchParams.get(name);
  if (!value) throw badRequest(`'${name}' is required.`);
  return value;
}

const CURRENCIES = new Set(["native", "USD", "EUR", "GBP"]);

export function readCurrency(url) {
  const raw = url.searchParams.get("currency") || "native";
  const value = raw === "native" ? raw : raw.toUpperCase();
  if (!CURRENCIES.has(value)) {
    throw badRequest(
      `currency must be one of native, USD, EUR, GBP (got '${raw}').`,
    );
  }
  return value;
}

export function readLimit(url, { fallback = 50, max = 200 } = {}) {
  const raw = url.searchParams.get("limit");
  if (raw === null) return fallback;
  const value = Number(raw);
  if (!Number.isInteger(value) || value < 1 || value > max) {
    throw badRequest(`limit must be an integer between 1 and ${max}.`);
  }
  return value;
}

export function readDate(url, name) {
  const raw = url.searchParams.get(name);
  if (!raw) return null;
  if (!/^\d{4}-\d{2}-\d{2}$/.test(raw)) {
    throw badRequest(`'${name}' must be an ISO date (YYYY-MM-DD), got '${raw}'.`);
  }
  return raw;
}
