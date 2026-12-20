// Pure-logic tests for the edge helpers. These run under plain `node --test` -- no
// workerd, no network -- so they stay fast enough to run on every change.

import assert from "node:assert/strict";
import { test } from "node:test";
import { readFile } from "node:fs/promises";
import zlib from "node:zlib";

import {
  ApiError, STORED_ENCODING, TTL, cacheKey, readCurrency, readDate, readLimit,
  rejectUnknown, reseal,
} from "../lib/http.js";
import { SLUG_FORM, splitSymbol } from "../lib/instruments.js";
import { summarise } from "../functions/v1/health.js";
import {
  available, isoCurrency, trailer, variantName,
} from "../functions/v1/history/[symbol].js";
import { present as presentAction } from "../functions/v1/actions/[symbol].js";

const u = (qs) => new URL(`https://example.test/v1/thing${qs}`);

test("cache key ignores scheme and host so a custom domain keeps the cache", () => {
  const a = cacheKey("https://bumpy.pages.dev/v1/quotes?symbols=AAPL");
  const b = cacheKey("https://api.example.com/v1/quotes?symbols=AAPL");
  assert.equal(a.url, b.url);
});

test("cache key sorts the query so parameter order is not two entries", () => {
  assert.equal(
    cacheKey("https://h/v1/x?b=2&a=1").url,
    cacheKey("https://h/v1/x?a=1&b=2").url,
  );
});

test("cache key still separates genuinely different requests", () => {
  assert.notEqual(
    cacheKey("https://h/v1/x?currency=EUR").url,
    cacheKey("https://h/v1/x?currency=USD").url,
  );
});

test("currency defaults to native and rejects anything unsupported", () => {
  assert.equal(readCurrency(u("")), "native");
  assert.equal(readCurrency(u("?currency=eur")), "EUR");
  assert.throws(() => readCurrency(u("?currency=JPY")), ApiError);
});

test("limit is bounded, and a non-integer is a 400 rather than a silent default", () => {
  assert.equal(readLimit(u("")), 50);
  assert.equal(readLimit(u("?limit=200")), 200);
  for (const bad of ["0", "201", "abc", "1.5", "-5"]) {
    assert.throws(() => readLimit(u(`?limit=${bad}`)), ApiError, `limit=${bad}`);
  }
});

test("dates must be ISO", () => {
  assert.equal(readDate(u("?from=2026-01-02"), "from"), "2026-01-02");
  assert.equal(readDate(u(""), "from"), null);
  assert.throws(() => readDate(u("?from=01/02/2026"), "from"), ApiError);
});

test("a four-letter suffix is a MIC; a share-class dash is not", () => {
  assert.deepEqual(splitSymbol("VOD.XLON"), ["VOD", "XLON"]);
  assert.deepEqual(splitSymbol("BRK-B"), ["BRK-B", null]);
  // '.DE' is a Yahoo suffix, not a MIC: it must not be mistaken for one.
  assert.deepEqual(splitSymbol("BMW.DE"), ["BMW.DE", null]);
});

test("quotes TTL is shorter than the intraday cadence", () => {
  assert.ok(TTL.quotes < 30 * 60);
  assert.ok(TTL.history > TTL.quotes);
  assert.ok(TTL.historyClosed > TTL.history);
});

test("inList produces PostgREST's in.() form, quoted for dotted symbols", async () => {
  const { inList } = await import("../lib/supabase.js");
  assert.equal(inList(["AAPL", "BMW.DE"]), 'in.("AAPL","BMW.DE")');
  // A quote in the input would break out of the filter; it is stripped, not escaped.
  assert.equal(inList(['A"B']), 'in.("AB")');
});

test("an or-filter keeps the in. operator PostgREST requires", async () => {
  const { inList } = await import("../lib/supabase.js");
  const filter = `(symbol.${inList(["AAPL"])},yahoo_symbol.${inList(["BMW.DE"])})`;
  assert.equal(filter, '(symbol.in.("AAPL"),yahoo_symbol.in.("BMW.DE"))');
  assert.ok(filter.includes("symbol.in."), "dropping 'in.' silently matches nothing");
});

test("a cross against EUR is dated by its real leg, not by the synthetic one", () => {
  // EUR is rate 1 with no stored row, so it has no date. Taking a naive minimum against
  // null yields null, which is how the live /v1/fx reported as_of: null.
  const effective = (a, b) => [a, b].filter(Boolean).sort()[0] ?? null;
  assert.equal(effective("2026-12-18", null), "2026-12-18");
  assert.equal(effective(null, "2026-12-18"), "2026-12-18");
  assert.equal(effective("2026-12-17", "2026-12-18"), "2026-12-17");
  assert.equal(effective(null, null), null);
});

test("MAX_ROWS matches PostgREST's server-side cap, not a wished-for limit", async () => {
  const { MAX_ROWS } = await import("../lib/supabase.js");
  // Asking for more is silently ignored: /v1/health reported 1000 of 1646 instruments
  // and computed freshness from the truncated sample.
  assert.equal(MAX_ROWS, 1000);
});

test("paging stops on a short page and flags only a real cap hit", () => {
  // Mirrors the loop in fx.js: a short batch ends the series; only exhausting every
  // page means the answer is incomplete.
  const pageUp = (total, maxPages, pageSize) => {
    let got = 0;
    for (let page = 0; ; page += 1) {
      if (page >= maxPages) return { got, truncated: true };
      const batch = Math.max(0, Math.min(pageSize, total - got));
      got += batch;
      if (batch < pageSize) return { got, truncated: false };
    }
  };
  assert.deepEqual(pageUp(2500, 20, 1000), { got: 2500, truncated: false });
  assert.deepEqual(pageUp(1000, 20, 1000), { got: 1000, truncated: false });
  assert.deepEqual(pageUp(999, 20, 1000), { got: 999, truncated: false });
  assert.deepEqual(pageUp(50000, 20, 1000), { got: 20000, truncated: true });
});

// --------------------------------------------------------- /v1/health freshness rule

test("a venue is judged by its stalest instrument, not its freshest", () => {
  // The XETR case of 19 Dec 2026: 13 instruments current, 329 a session behind. Grouping
  // on max made the whole venue read "18 Dec" and /v1/health reported ~320 behind against
  // a true 773 of 1,646 -- blind in the one endpoint built to detect staleness.
  const markets = [
    {
      mic: "XETR",
      instruments: 342,
      oldest_last_date: "2026-12-10",
      newest_last_date: "2026-12-18",
      instruments_behind: 329,
      stale_quotes: 0,
    },
  ];
  const { behind } = summarise(markets, "2026-12-15");
  assert.equal(behind.length, 1, "a venue whose worst line is 8 days old is behind");
});

test("a partial lag is counted but does not make a market behind", () => {
  // Yahoo publishes some lines' closes hours after others, so instruments_behind is
  // routinely nonzero. Degrading on it would open an issue every single day.
  const markets = [
    {
      mic: "XETR",
      instruments: 342,
      oldest_last_date: "2026-12-17",
      newest_last_date: "2026-12-18",
      instruments_behind: 251,
      stale_quotes: 0,
    },
  ];
  const { behind, lagging } = summarise(markets, "2026-12-15");
  assert.equal(behind.length, 0, "one session behind is not a stale venue");
  assert.equal(lagging, 251, "but it is still reported");
});

test("totals add up across markets", () => {
  const markets = [
    { mic: "A", instruments: 10, oldest_last_date: "2026-12-18", instruments_behind: 1, stale_quotes: 2 },
    { mic: "B", instruments: 5, oldest_last_date: "2026-12-18", instruments_behind: 0, stale_quotes: 3 },
  ];
  const { total, stale, lagging } = summarise(markets, "2026-12-15");
  assert.equal(total, 15);
  assert.equal(stale, 5);
  assert.equal(lagging, 1);
});

// ------------------------------------ /v1/history currency aliasing (19 Dec 2026)

const AAPL = {
  native_currency: "USD",
  variants: { native: { currency: "native" }, EUR: { currency: "EUR" }, GBP: { currency: "GBP" } },
};
const NESTLE = {
  native_currency: "CHF",
  variants: {
    native: { currency: "native" }, USD: { currency: "USD" },
    EUR: { currency: "EUR" }, GBP: { currency: "GBP" },
  },
};

test("asking for a USD-native instrument in USD serves its native series", () => {
  // The backfill skips converting a series to the currency it is already in, so no USD
  // file exists for Apple -- and "give me Apple in dollars" 404'd.
  assert.equal(variantName(AAPL, "USD"), "native");
  assert.equal(variantName(AAPL, "native"), "native");
});

test("a real converted variant is still preferred over the alias", () => {
  // Nestle is CHF-native and does store a USD file; the alias must not shadow it.
  assert.equal(variantName(NESTLE, "USD"), "USD");
  assert.equal(variantName(NESTLE, "CHF"), "native");
});

test("a currency that is genuinely absent still misses", () => {
  assert.equal(variantName(AAPL, "JPY"), "JPY");
  assert.equal(AAPL.variants[variantName(AAPL, "JPY")], undefined);
});

test("the available list names the native currency a caller can actually ask for", () => {
  assert.deepEqual(available(AAPL), ["EUR", "GBP", "USD", "native"]);
  assert.deepEqual(available(NESTLE), ["CHF", "EUR", "GBP", "USD", "native"]);
});

test("x-currency reports an ISO code, never the word native", () => {
  assert.equal(isoCurrency(AAPL, AAPL.variants.native, "native"), "USD");
  assert.equal(isoCurrency(AAPL, AAPL.variants.EUR, "EUR"), "EUR");
});

// -- unsupported query parameters -------------------------------------------------
//
// `offset` returned page 1 while the caller counted it as page 2, and `adjusted` was
// documented for /v1/history but never implemented. Both were accepted and discarded.

test("an unknown parameter is a 400 rather than a silently ignored one", () => {
  assert.throws(
    () => rejectUnknown(u("?exchange=XLON&offset=200"), ["exchange", "limit"]),
    (err) => err instanceof ApiError && err.status === 400
      && err.code === "unsupported_parameter" && /offset/.test(err.message),
  );
});

test("the rejection names what the endpoint does accept", () => {
  assert.throws(
    () => rejectUnknown(u("?mic=XLON"), ["exchange", "type"]),
    /accepts exchange, type/,
  );
});

test("a hint is attached to the parameter it belongs to", () => {
  assert.throws(
    () => rejectUnknown(u("?offset=5"), ["cursor"], { offset: "Use next_cursor." }),
    /Use next_cursor\./,
  );
});

test("every unknown parameter is reported, not just the first", () => {
  assert.throws(() => rejectUnknown(u("?mic=X&offset=5"), ["exchange"]), /mic, offset/);
});

test("known parameters pass, including ones left empty", () => {
  assert.doesNotThrow(() => rejectUnknown(u("?exchange=&limit=5"), ["exchange", "limit"]));
});

test("the cache-buster is allowed everywhere, since the edge keys on the whole URL", () => {
  assert.doesNotThrow(() => rejectUnknown(u("?_=12345"), []));
});

test("an endpoint taking no parameters still accepts a bare path", () => {
  assert.doesNotThrow(() => rejectUnknown(u(""), []));
});

// -- slug as an identifier ---------------------------------------------------------
//
// The app persists `slug` because it is the only immutable identifier, so it has to be
// accepted wherever a symbol is. It used to 404: `splitSymbol` wants a 4-letter MIC
// suffix, so a slug fell through as a bare ticker and matched nothing.

test("a slug is recognised, in either case", () => {
  assert.ok(SLUG_FORM.test("bbg000b9xry4-xnas"));
  assert.ok(SLUG_FORM.test("BBG000B9XRY4-XNAS".toLowerCase()));
});

test("a ticker is never mistaken for a slug", () => {
  for (const t of ["AAPL", "ULVR.L", "ULVR.XLON", "BRK-B", "BMW.DE"]) {
    assert.equal(SLUG_FORM.test(t.toLowerCase()), false, t);
  }
});

test("a slug-shaped string with the wrong venue length is not a slug", () => {
  assert.equal(SLUG_FORM.test("bbg000b9xry4-xna"), false);
  assert.equal(SLUG_FORM.test("bbg000b9xry4-xnass"), false);
});

test("splitSymbol leaves a slug alone rather than splitting on its hyphen", () => {
  assert.deepEqual(splitSymbol("bbg000b9xry4-xnas"), ["bbg000b9xry4-xnas", null]);
});

// -- corporate actions -------------------------------------------------------------
//
// The daily series carries RAW closes, so a split is an unexplained cliff in it. These
// rows are what lets a client adjust quantities instead of misreading the price.

test("a split emits a ratio and no currency", () => {
  const out = presentAction({
    kind: "split", ex_date: "2020-08-31", ratio: "4", amount: null, currency: null,
  });
  assert.deepEqual(out, { kind: "split", ex_date: "2020-08-31", ratio: "4" });
});

test("a dividend emits an amount with its currency", () => {
  const out = presentAction({
    kind: "dividend", ex_date: "2026-11-07", ratio: null, amount: "0.26", currency: "USD",
  });
  assert.deepEqual(out, {
    kind: "dividend", ex_date: "2026-11-07", amount: "0.26", currency: "USD",
  });
});

test("amounts and ratios stay strings, so a third does not become a double", () => {
  // numeric(18,8) serialises as a JSON number unless cast ::text, and a 1-for-3 reverse
  // split is 0.33333333 -- exactly the value that must not be rounded.
  const out = presentAction({ kind: "split", ex_date: "2019-05-01", ratio: "0.33333333" });
  assert.equal(typeof out.ratio, "string");
  assert.equal(out.ratio, "0.33333333");
});

// -- pre-compressed passthrough ------------------------------------------------------
//
// The app could not read /v1/history at all until 20 Dec 2026: the runtime compresses a
// body to match its `content-encoding` header instead of trusting it, so declaring gzip
// produced gzip-in-gzip, and `Accept-Encoding: identity` had the header stripped. These
// pin the header contract that `encodeBody: "manual"` depends on.

const sealed = (headers) => new Response("body", { headers });

test("reseal turns the sidecar into content-encoding", () => {
  const out = reseal(sealed({ [STORED_ENCODING]: "gzip" }));
  assert.equal(out.headers.get("content-encoding"), "gzip");
});

test("reseal strips the sidecar so clients never see the internal marker", () => {
  const out = reseal(sealed({ [STORED_ENCODING]: "gzip" }));
  assert.equal(out.headers.get(STORED_ENCODING), null);
});

test("reseal leaves an uncompressed response without a content-encoding", () => {
  const out = reseal(sealed({ "content-type": "application/json" }));
  assert.equal(out.headers.get("content-encoding"), null);
  assert.equal(out.headers.get("content-type"), "application/json");
});

test("reseal applies overrides, which is how x-cache is stamped", () => {
  const out = reseal(sealed({ [STORED_ENCODING]: "gzip" }), { "x-cache": "HIT" });
  assert.equal(out.headers.get("x-cache"), "HIT");
  assert.equal(out.headers.get("content-encoding"), "gzip");
});

test("reseal keeps status and the other headers intact", () => {
  const res = new Response("body", {
    status: 200,
    headers: { [STORED_ENCODING]: "gzip", etag: 'W/"abc"', "x-first-date": "1986-03-13" },
  });
  const out = reseal(res, { "x-cache": "MISS" });
  assert.equal(out.status, 200);
  assert.equal(out.headers.get("etag"), 'W/"abc"');
  assert.equal(out.headers.get("x-first-date"), "1986-03-13");
});

test("the history endpoint declares no content-encoding of its own", async () => {
  // It must emit the sidecar only: a literal `content-encoding: gzip` here is what the
  // runtime double-compresses, and it is the bug the app reported.
  const src = await readFile(
    new URL("../functions/v1/history/[symbol].js", import.meta.url),
    "utf8",
  );
  assert.ok(!/"content-encoding"\s*:/.test(src));
  assert.ok(src.includes("[STORED_ENCODING]: \"gzip\""));
});

// -- gzip framing --------------------------------------------------------------------
//
// The edge wraps two raw deflate fragments in gzip framing. Node's zlib stands in for the
// client's decoder here, which is the point: the bug this format replaced was a decoder
// disagreement, not a bug in our own arithmetic.

const fragment = (text) =>
  zlib.deflateRawSync(Buffer.from(text), {
    level: 9,
    finishFlush: zlib.constants.Z_SYNC_FLUSH, // no final block -- appendable
  });

const GZIP_HEADER = Buffer.from([0x1f, 0x8b, 8, 0, 0, 0, 0, 0, 0, 3]);

test("framed fragments gunzip as one member", () => {
  const a = '["2025-12-31",1,2,3,4,5,6]\n';
  const b = '["2026-12-18",7,8,9,10,11,12]\n';
  const text = a + b;
  const body = Buffer.concat([
    GZIP_HEADER,
    fragment(a),
    fragment(b),
    Buffer.from(trailer(zlib.crc32(Buffer.from(text)), text.length)),
  ]);

  assert.equal(zlib.gunzipSync(body).toString(), text);
  // And both rows survive -- the failure the old format produced was a short series,
  // not a corrupt one, so asserting only "it decodes" would have passed back then too.
  assert.equal(zlib.gunzipSync(body).toString().trim().split("\n").length, 2);
});

test("a wrong trailer is caught rather than silently truncating", () => {
  const text = '["2026-12-18",1,2,3,4,5,6]\n';
  const body = Buffer.concat([
    GZIP_HEADER,
    fragment(text),
    Buffer.from(trailer(0xdeadbeef, text.length)),
  ]);
  // zlib words a CRC mismatch as "incorrect data check".
  assert.throws(() => zlib.gunzipSync(body), /incorrect data check/i);
});

test("the trailer is little-endian, which is the easy byte order to get wrong", () => {
  assert.equal(Buffer.from(trailer(0x12345678, 1000)).toString("hex"), "030078563412e8030000");
});
