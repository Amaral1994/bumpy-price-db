// Alias resolution at the edge.
//
// The property that matters most here is an ordering one: **a real listing must always
// beat an alias.** A real listing has prices of its own, so an alias that outranked it
// would silently serve a different fund's series under a ticker the app had already
// rendered. The generator refuses to emit such a row and `check_db.py` asserts the table
// holds none, but those protect the data; this protects the behaviour whatever the data
// says.
//
// The second is that "several rows" and "ambiguous" are not the same thing. `CSPX` is a
// real listing on both London and Amsterdam and we hold neither, so a bare `CSPX` matches
// two alias rows that agree on the answer. Ambiguity is about the answer.
//
// `select()` goes through global fetch, so these stub fetch rather than reach for a module
// loader -- the whole resolve path runs, PostgREST filters included.

import assert from "node:assert/strict";
import { test } from "node:test";

import { resolve } from "../lib/instruments.js";

const ENV = { SUPABASE_URL: "https://db.test", SUPABASE_ANON_KEY: "anon" };

const TARGET = {
  id: 7,
  slug: "bbg000qxm7s8-xetr",
  symbol: "SXR8",
  yahoo_symbol: "SXR8.DE",
  name: "ISHARES CORE S&P 500",
  type: "etf",
  mic: "XETR",
  currency: "EUR",
  price_unit: "major",
  country: "DE",
  timezone: "Europe/Berlin",
  first_date: "2010-05-19",
  last_date: "2026-12-23",
};

/**
 * Stub PostgREST. `tables` maps a table name to a function of the query parameters,
 * so a test can make `instruments` and `alias_targets` answer independently.
 */
function stub(tables) {
  const calls = [];
  // `withCache` reaches for the Workers cache, which plain node does not have -- and it
  // reports the resulting TypeError as a 503, so without this every handler test fails
  // with "caches is not defined" rather than anything about aliases. A miss-then-store
  // stub is enough: these tests are about what the handler computes, not what it caches.
  globalThis.caches = {
    default: { match: async () => undefined, put: async () => {} },
  };
  globalThis.fetch = async (url) => {
    const parsed = new URL(url);
    const table = parsed.pathname.split("/").pop();
    const params = Object.fromEntries(parsed.searchParams);
    calls.push({ table, params });
    const rows = (tables[table] || (() => []))(params);
    return new Response(JSON.stringify(rows), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  };
  return calls;
}

/** A Pages-function context. `waitUntil` is what the cache write is handed to. */
const ctx = (path) => ({
  request: new Request(`https://h${path}`),
  env: ENV,
  waitUntil: () => {},
});

const alias = (symbol, mic, target = TARGET) => ({
  alias_symbol: symbol,
  alias_mic: mic,
  ...target,
});

test("an alias resolves to the instrument we actually hold", async () => {
  stub({
    instruments: () => [],
    alias_targets: (p) => (p.alias_symbol === "eq.CSPX" ? [alias("CSPX", "XLON")] : []),
  });
  const found = await resolve(ENV, "CSPX");
  assert.equal(found.slug, "bbg000qxm7s8-xetr");
  assert.equal(found.symbol, "SXR8");
});

test("an aliased answer always discloses what was asked for", async () => {
  stub({
    instruments: () => [],
    alias_targets: () => [alias("CSPX", "XLON")],
  });
  const found = await resolve(ENV, "CSPX");
  assert.equal(found.aliased_from, "CSPX.XLON");
});

test("a direct hit carries no aliased_from", async () => {
  stub({ instruments: () => [TARGET] });
  const found = await resolve(ENV, "SXR8");
  assert.equal(found.aliased_from, undefined);
});

test("SYMBOL.MIC form resolves through an alias", async () => {
  stub({
    instruments: () => [],
    alias_targets: (p) =>
      p.alias_symbol === "eq.CSPX" && p.alias_mic === "eq.XLON"
        ? [alias("CSPX", "XLON")]
        : [],
  });
  const found = await resolve(ENV, "CSPX.XLON");
  assert.equal(found.slug, "bbg000qxm7s8-xetr");
  assert.equal(found.aliased_from, "CSPX.XLON");
});

test("a real listing beats an alias on the same ticker", async () => {
  // The alias table is deliberately wrong here. Ordering alone must save it.
  const real = { ...TARGET, slug: "bbg0015vqkl7-xlon", symbol: "CSPX", mic: "XLON" };
  const calls = stub({
    instruments: () => [real],
    alias_targets: () => [alias("CSPX", "XLON")],
  });
  const found = await resolve(ENV, "CSPX.XLON");
  assert.equal(found.slug, "bbg0015vqkl7-xlon");
  assert.equal(found.aliased_from, undefined);
  // And the alias table was never even consulted.
  assert.ok(!calls.some((c) => c.table === "alias_targets"));
});

test("two alias rows agreeing on one target are not ambiguous", async () => {
  // CSPX is a real listing on London AND Amsterdam; we hold neither, so both are
  // aliases, and they point at the same fund. The answer is unambiguous.
  stub({
    instruments: () => [],
    alias_targets: () => [alias("CSPX", "XLON"), alias("CSPX", "XAMS")],
  });
  const found = await resolve(ENV, "CSPX");
  assert.equal(found.slug, "bbg000qxm7s8-xetr");
  assert.equal(found.aliased_from, "CSPX.XAMS,CSPX.XLON");
});

test("two alias rows disagreeing on the target are ambiguous", async () => {
  const other = { ...TARGET, id: 9, slug: "bbg006kzcy35-xetr", symbol: "IS3N" };
  stub({
    instruments: () => [],
    alias_targets: () => [alias("XX", "XLON"), alias("XX", "XAMS", other)],
  });
  await assert.rejects(
    () => resolve(ENV, "XX"),
    (err) => {
      assert.equal(err.status, 409);
      assert.equal(err.code, "ambiguous_symbol");
      assert.match(err.message, /XX\.XAMS, XX\.XLON|XX\.XLON, XX\.XAMS/);
      return true;
    },
  );
});

test("a genuinely ambiguous real ticker still 409s before aliases are reached", async () => {
  const boeing = { ...TARGET, slug: "bbg000bcsst7-xnys", symbol: "BA", mic: "XNYS" };
  const bae = { ...TARGET, slug: "bbg000bd5t18-xlon", symbol: "BA", mic: "XLON" };
  const calls = stub({
    instruments: () => [boeing, bae],
    alias_targets: () => [alias("BA", "XSWX")],
  });
  await assert.rejects(
    () => resolve(ENV, "BA"),
    (err) => {
      assert.equal(err.status, 409);
      assert.match(err.message, /BA\.XNYS/);
      return true;
    },
  );
  assert.ok(!calls.some((c) => c.table === "alias_targets"));
});

test("an unknown ticker still 404s once aliases miss too", async () => {
  stub({ instruments: () => [], alias_targets: () => [] });
  await assert.rejects(
    () => resolve(ENV, "NOPE"),
    (err) => {
      assert.equal(err.status, 404);
      assert.equal(err.code, "not_found");
      return true;
    },
  );
});

test("a slug never consults the alias table", async () => {
  const calls = stub({ instruments: () => [TARGET], alias_targets: () => [] });
  await resolve(ENV, "bbg000qxm7s8-xetr");
  assert.ok(!calls.some((c) => c.table === "alias_targets"));
});

test("a provider symbol is tried before the alias table", async () => {
  const calls = stub({
    instruments: (p) => (p.yahoo_symbol === "eq.SXR8.DE" ? [TARGET] : []),
    alias_targets: () => [alias("SXR8.DE", "XLON")],
  });
  const found = await resolve(ENV, "SXR8.DE");
  assert.equal(found.aliased_from, undefined);
  assert.ok(!calls.some((c) => c.table === "alias_targets"));
});

test("the alias query filters on the alias ticker, not the target's", async () => {
  const calls = stub({ instruments: () => [], alias_targets: () => [alias("CSPX", "XLON")] });
  await resolve(ENV, "CSPX");
  const call = calls.find((c) => c.table === "alias_targets");
  assert.equal(call.params.alias_symbol, "eq.CSPX");
  assert.equal(call.params.symbol, undefined);
});

// --- /v1/quotes -------------------------------------------------------------
//
// The batch endpoint resolves separately from `resolve()`, so aliasing had to be wired
// into it a second time. These pin the two properties that differ from the single-symbol
// path: a direct hit must not cost an alias lookup, and an ambiguous alias must land in
// `missing` rather than be answered by the first row back.

const QUOTE = {
  price: "512.340000", prev_close: "510.000000", change: "2.340000",
  change_pct: "0.4588", as_of: "2026-12-23T16:00:00Z", market_state: "CLOSED",
  is_stale: false,
};

test("an alias quote discloses what was asked for and keeps the sent symbol", async () => {
  const mod = await import("../functions/v1/quotes.js");
  stub({
    instruments: (p) =>
      p.id ? [{ ...TARGET, latest_quote: QUOTE }] : [],
    instrument_aliases: () => [{ symbol: "CSPX", mic: "XLON", instrument_id: 7 }],
  });
  const res = await mod.onRequestGet(ctx("/v1/quotes?symbols=CSPX"));
  const body = await res.json();
  assert.equal(body.items.length, 1);
  // Matching back to the caller's own list must keep working.
  assert.equal(body.items[0].symbol, "CSPX");
  assert.equal(body.items[0].slug, "bbg000qxm7s8-xetr");
  assert.equal(body.items[0].aliased_from, "CSPX.XLON");
  assert.deepEqual(body.missing, []);
});

test("a direct hit never reaches the alias table", async () => {
  const mod = await import("../functions/v1/quotes.js");
  const calls = stub({
    instruments: () => [{ ...TARGET, latest_quote: QUOTE }],
    instrument_aliases: () => [{ symbol: "SXR8", mic: "XLON", instrument_id: 99 }],
  });
  const res = await mod.onRequestGet(ctx("/v1/quotes?symbols=SXR8"));
  const body = await res.json();
  assert.equal(body.items[0].aliased_from, undefined);
  assert.ok(!calls.some((c) => c.table === "instrument_aliases"));
});

test("an alias pointing at two instruments stays in missing", async () => {
  const mod = await import("../functions/v1/quotes.js");
  stub({
    instruments: (p) => (p.id ? [{ ...TARGET, latest_quote: QUOTE }] : []),
    instrument_aliases: () => [
      { symbol: "XX", mic: "XLON", instrument_id: 7 },
      { symbol: "XX", mic: "XAMS", instrument_id: 9 },
    ],
  });
  const res = await mod.onRequestGet(ctx("/v1/quotes?symbols=XX"));
  const body = await res.json();
  assert.deepEqual(body.items, []);
  assert.deepEqual(body.missing, ["XX"]);
});

test("an unknown symbol is still reported as missing, not an error", async () => {
  const mod = await import("../functions/v1/quotes.js");
  stub({ instruments: () => [], instrument_aliases: () => [] });
  const res = await mod.onRequestGet(ctx("/v1/quotes?symbols=NOPE"));
  assert.equal(res.status, 200);
  assert.deepEqual((await res.json()).missing, ["NOPE"]);
});

// --- /v1/instruments?search= ------------------------------------------------
//
// Search is the app's only discovery path, so an alias that does not surface here cannot
// be found at all: nothing tells a holder of CSPX that SXR8 is the same fund.

test("an alias surfaces in search under the ticker that was typed", async () => {
  const mod = await import("../functions/v1/instruments.js");
  stub({
    instruments: () => [],
    alias_targets: () => [
      { ...alias("CSPX", "XLON"), is_active: true, is_delisted: false },
    ],
  });
  const body = await (await mod.onRequestGet(ctx("/v1/instruments?search=CSPX"))).json();
  assert.equal(body.items.length, 1);
  assert.equal(body.items[0].symbol, "CSPX");
  // Everything else describes what is served, so slug is always the thing to fetch.
  assert.equal(body.items[0].slug, "bbg000qxm7s8-xetr");
  assert.equal(body.items[0].currency, "EUR");
  assert.equal(body.items[0].aliased_from, "CSPX.XLON");
});

test("search without a term never consults the alias table", async () => {
  const mod = await import("../functions/v1/instruments.js");
  const calls = stub({ instruments: () => [], alias_targets: () => [] });
  await mod.onRequestGet(ctx("/v1/instruments"));
  assert.ok(!calls.some((c) => c.table === "alias_targets"));
});

test("a later page never consults the alias table", async () => {
  // Aliases are appended to the first page only: the cursor orders on instruments.id and
  // an alias has no place in that sequence.
  const mod = await import("../functions/v1/instruments.js");
  const calls = stub({ instruments: () => [], alias_targets: () => [] });
  await mod.onRequestGet(ctx("/v1/instruments?search=CSPX&cursor=500"));
  assert.ok(!calls.some((c) => c.table === "alias_targets"));
});

test("search filters aliases on the venue typed, not the target's", async () => {
  const mod = await import("../functions/v1/instruments.js");
  const calls = stub({ instruments: () => [], alias_targets: () => [] });
  await mod.onRequestGet(ctx("/v1/instruments?search=CSPX&exchange=XLON"));
  const call = calls.find((c) => c.table === "alias_targets");
  assert.equal(call.params.alias_mic, "eq.XLON");
  assert.equal(call.params.mic, undefined);
});

test("a real listing already in the page is not repeated as an alias of itself", async () => {
  const mod = await import("../functions/v1/instruments.js");
  stub({
    instruments: () => [{ ...TARGET, is_active: true, is_delisted: false }],
    alias_targets: () => [
      { ...alias("SXR8", "XLON"), is_active: true, is_delisted: false },
    ],
  });
  const body = await (await mod.onRequestGet(ctx("/v1/instruments?search=SXR8"))).json();
  assert.equal(body.items.length, 1);
  assert.equal(body.items[0].aliased_from, undefined);
});

test("a delisted target is reported as delisted through its alias", async () => {
  const mod = await import("../functions/v1/instruments.js");
  stub({
    instruments: () => [],
    alias_targets: () => [
      { ...alias("ZZZ", "XLON"), is_active: true, is_delisted: true },
    ],
  });
  const body = await (await mod.onRequestGet(ctx("/v1/instruments?search=ZZZ"))).json();
  assert.equal(body.items[0].is_delisted, true);
});

// --- deploy order ------------------------------------------------------------
//
// This function and migration 0013 ship separately. An edge deployed first must not turn
// today's clean 404 into a 503 on every unknown symbol.

test("a missing alias table leaves a 404 a 404", async () => {
  stub({
    instruments: () => [],
    alias_targets: () => { throw new Error("relation does not exist"); },
  });
  await assert.rejects(
    () => resolve(ENV, "CSPX"),
    (err) => {
      assert.equal(err.status, 404);
      return true;
    },
  );
});

test("a missing alias table leaves an unknown quote in missing", async () => {
  const mod = await import("../functions/v1/quotes.js");
  stub({
    instruments: () => [],
    instrument_aliases: () => { throw new Error("relation does not exist"); },
  });
  const res = await mod.onRequestGet(ctx("/v1/quotes?symbols=CSPX"));
  assert.equal(res.status, 200);
  assert.deepEqual((await res.json()).missing, ["CSPX"]);
});

test("a missing alias table leaves search working", async () => {
  const mod = await import("../functions/v1/instruments.js");
  stub({
    instruments: () => [{ ...TARGET, is_active: true, is_delisted: false }],
    alias_targets: () => { throw new Error("relation does not exist"); },
  });
  const res = await mod.onRequestGet(ctx("/v1/instruments?search=SXR8"));
  assert.equal(res.status, 200);
  assert.equal((await res.json()).items.length, 1);
});

test("search returns one row per fund, not one per alias venue", async () => {
  // CSPX is a real listing on London AND Amsterdam; we hold neither, so the alias table
  // has two rows that agree on the answer. Two search results for one fund is wrong.
  const mod = await import("../functions/v1/instruments.js");
  stub({
    instruments: () => [],
    alias_targets: () => [
      { ...alias("CSPX", "XLON"), is_active: true, is_delisted: false },
      { ...alias("CSPX", "XAMS"), is_active: true, is_delisted: false },
    ],
  });
  const body = await (await mod.onRequestGet(ctx("/v1/instruments?search=CSPX"))).json();
  assert.equal(body.items.length, 1);
  assert.equal(body.items[0].aliased_from, "CSPX.XAMS,CSPX.XLON");
});

test("search keeps two rows when one ticker aliases two different funds", async () => {
  // The opposite error: deduping on symbol alone would pick whichever came back first.
  const other = { ...TARGET, id: 9, slug: "bbg006kzcy35-xetr", symbol: "IS3N" };
  const mod = await import("../functions/v1/instruments.js");
  stub({
    instruments: () => [],
    alias_targets: () => [
      { ...alias("XX", "XLON"), is_active: true, is_delisted: false },
      { ...alias("XX", "XAMS", other), is_active: true, is_delisted: false },
    ],
  });
  const body = await (await mod.onRequestGet(ctx("/v1/instruments?search=XX"))).json();
  assert.equal(body.items.length, 2);
  assert.deepEqual(body.items.map((i) => i.slug).sort(),
    ["bbg000qxm7s8-xetr", "bbg006kzcy35-xetr"]);
});
