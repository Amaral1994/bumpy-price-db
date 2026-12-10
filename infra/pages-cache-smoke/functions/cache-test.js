// Smoke test for the open question in CLAUDE.md: does the Cache API actually work on
// *.pages.dev? The entire read-API caching design depends on it, and the only evidence
// so far is one line of Cloudflare documentation.
//
// Each MISS mints a fresh nonce and stores the response for 60 s. If the Cache API works,
// a second request within that window returns the SAME nonce and reports HIT.

export async function onRequest(context) {
  const { request, waitUntil } = context;
  const cache = caches.default;

  // Normalise the cache key so query-string noise cannot skew the result.
  const url = new URL(request.url);
  url.search = "";
  const key = new Request(url.toString(), { method: "GET" });

  const cached = await cache.match(key);
  if (cached) {
    const hit = new Response(cached.body, cached);
    hit.headers.set("x-smoke-cache", "HIT");
    return hit;
  }

  const body = JSON.stringify({
    nonce: crypto.randomUUID(),
    minted_at: new Date().toISOString(),
    colo: request.cf?.colo ?? "unknown",
  });

  const fresh = new Response(body, {
    headers: {
      "content-type": "application/json",
      "cache-control": "public, max-age=60",
      "x-smoke-cache": "MISS",
    },
  });

  waitUntil(cache.put(key, fresh.clone()));
  return fresh;
}
