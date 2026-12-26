// GET /v1/quotes?symbols=AAPL,VOD.XLON&currency=EUR
//
// Batch is the point: one call with 100 symbols costs the same as one with one, and the
// whole API shares a 100k/day ceiling. An unknown symbol lands in `missing` rather than
// failing the request -- a portfolio screen should render the 99 names it can.

import {
  CORS, TTL, badRequest, errorResponse, json, readCurrency, rejectUnknown, withCache,
} from "../../lib/http.js";
import { inList, select } from "../../lib/supabase.js";
import { splitSymbol } from "../../lib/instruments.js";

const MAX_SYMBOLS = 100;

const QUOTE_FIELDS =
  // ::text on every numeric. PostgREST emits `numeric` as a JSON number otherwise, and a
  // client parsing that as a double loses cents -- which is the whole reason docs/API.md
  // promises decimal strings.
  "id,slug,symbol,yahoo_symbol,mic,currency," +
  "latest_quote(price::text,prev_close::text,change::text,change_pct::text," +
  "as_of,market_state,is_stale)";

export async function onRequestOptions() {
  return new Response(null, { status: 204, headers: CORS });
}

export async function onRequestGet(context) {
  try {
    const url = new URL(context.request.url);
    const symbols = readSymbols(url);
    const currency = readCurrency(url);
    return await withCache(context, TTL.quotes, () =>
      quotes(context.env, symbols, currency),
    );
  } catch (err) {
    return errorResponse(err);
  }
}

export function readSymbols(url) {
  rejectUnknown(url, ["symbols", "currency"]);
  const raw = (url.searchParams.get("symbols") || "").trim();
  if (!raw) throw badRequest("'symbols' is required: a comma-separated list.");
  const symbols = [...new Set(raw.split(",").map((s) => s.trim()).filter(Boolean))];
  if (symbols.length === 0) throw badRequest("'symbols' contained no usable values.");
  if (symbols.length > MAX_SYMBOLS) {
    throw badRequest(`At most ${MAX_SYMBOLS} symbols per request, got ${symbols.length}.`);
  }
  return symbols;
}

async function quotes(env, symbols, currency) {
  const bare = symbols.map((s) => splitSymbol(s)[0]);

  const rows = await select(env, "instruments", {
    select: QUOTE_FIELDS,
    or: `(symbol.${inList(bare)},yahoo_symbol.${inList(symbols)})`,
    limit: MAX_SYMBOLS * 4,
  });

  const direct = new Map();
  for (const requested of symbols) {
    const [symbol, mic] = splitSymbol(requested);
    // A caller may send the canonical symbol, SYMBOL.MIC, or the provider symbol the
    // brief's own examples use (VWCE.DE, BMW.DE). '.DE' is a Yahoo suffix, not a MIC,
    // so it cannot be resolved by splitting alone.
    const match =
      rows.find((r) => r.symbol === symbol && (!mic || r.mic.trim() === mic)) ||
      rows.find((r) => r.yahoo_symbol === requested);
    if (match?.latest_quote) direct.set(requested, match);
  }

  // Whatever is left over may be a cross-listing we hold elsewhere. Resolved in one
  // extra pair of reads, and only when something actually missed, so the common case
  // still costs two subrequests.
  const aliased = await aliasQuotes(
    env,
    symbols.filter((s) => !direct.has(s)),
  );

  const all = [...direct.values(), ...[...aliased.values()].map((a) => a.row)];
  const rate = currency === "native" ? null : await fxRates(env, all, currency);

  const items = [];
  const seen = new Set();
  for (const requested of symbols) {
    const hit = direct.get(requested);
    if (hit) {
      seen.add(requested);
      items.push(present(requested, hit, hit.latest_quote, currency, rate));
      continue;
    }
    const via = aliased.get(requested);
    if (via) {
      seen.add(requested);
      // `symbol` deliberately stays the string that was sent: this is a batch endpoint
      // and the caller matches items back to its own list by it. `slug` already names
      // the instrument actually served, and `aliased_from` says it is not a direct hit.
      items.push({
        ...present(requested, via.row, via.row.latest_quote, currency, rate),
        aliased_from: via.aliased_from,
      });
    }
  }

  return json(
    { items, missing: symbols.filter((s) => !seen.has(s)) },
    { ttl: TTL.quotes },
  );
}

/**
 * Alias rows, or none if the alias table is not there yet.
 *
 * Deploy order would otherwise matter in the worst way: this function and migration 0013
 * ship separately, and an edge deployed first would turn every unknown symbol into a 503
 * `upstream_unavailable` instead of the 404 it is today -- a regression on the common
 * path, caused by a feature that is merely absent. Aliases are an enhancement, so their
 * absence degrades to "no alias". It is safe to swallow because the loud check lives
 * elsewhere: `check_db.py` asserts the table, its grant and the view's `security_invoker`,
 * so a genuinely broken alias layer still fails somewhere that reports it.
 */
async function aliasRows(env, table, params) {
  try {
    return await select(env, table, params);
  } catch {
    return [];
  }
}

/**
 * Quotes for symbols that no listing of ours answers, via the alias table.
 *
 * Returns a map of the requested string to `{row, aliased_from}`. A symbol whose aliases
 * point at **several different instruments** is left out, so it stays in `missing` rather
 * than being answered by whichever row came back first. That is deliberately stricter
 * than this endpoint's existing behaviour for real ambiguity (`COST` still returns
 * Costain Group -- a known bug, tracked separately), because there is no reason to add a
 * second instance of it while building something new.
 */
async function aliasQuotes(env, missing) {
  if (missing.length === 0) return new Map();

  const bare = missing.map((s) => splitSymbol(s)[0]);
  const aliases = await aliasRows(env, "instrument_aliases", {
    select: "symbol,mic,instrument_id",
    symbol: inList(bare),
    limit: String(MAX_SYMBOLS * 4),
  });
  if (aliases.length === 0) return new Map();

  const rows = await select(env, "instruments", {
    select: QUOTE_FIELDS,
    id: inList([...new Set(aliases.map((a) => a.instrument_id))]),
    limit: String(MAX_SYMBOLS * 4),
  });
  const byId = new Map(rows.map((r) => [r.id, r]));

  const out = new Map();
  for (const requested of missing) {
    const [symbol, mic] = splitSymbol(requested);
    const hits = aliases.filter(
      (a) => a.symbol === symbol && (!mic || a.mic.trim() === mic),
    );
    const targets = [...new Set(hits.map((a) => a.instrument_id))];
    if (targets.length !== 1) continue;      // none, or genuinely ambiguous
    const row = byId.get(targets[0]);
    if (!row?.latest_quote) continue;
    out.set(requested, {
      row,
      aliased_from: hits
        .map((a) => `${a.symbol}.${a.mic.trim()}`)
        .sort()
        .join(","),
    });
  }
  return out;
}

/**
 * Convert via the stored EUR-base table. Prices are strings end to end everywhere else;
 * here they must become numbers to be multiplied, so the result is rounded back to six
 * decimal places -- the scale the schema stores -- rather than emitted as a raw float.
 */
function present(requested, instrument, quote, currency, rate) {
  const native = instrument.currency.trim();
  const factor = currency === "native" || currency === native ? null : rate?.[native];

  // Values arrive as strings and leave as strings. Only a conversion goes through a
  // Number, and it is rounded straight back to the six decimals the schema stores.
  const convert = (value) => {
    if (value === null || value === undefined) return null;
    if (!factor) return String(value);
    return (Number(value) * factor).toFixed(6);
  };

  return {
    symbol: requested,
    slug: instrument.slug,
    price: convert(quote.price),
    currency: factor ? currency : native,
    prev_close: convert(quote.prev_close),
    change: convert(quote.change),
    // A ratio is unit-free: converting it as if it were a price would be wrong.
    change_pct: quote.change_pct,
    as_of: quote.as_of,
    market_state: quote.market_state,
    is_stale: quote.is_stale,
    ...(factor ? { native_currency: native } : {}),
  };
}

/** EUR-base rates for every native currency in the result, crossed to `currency`. */
async function fxRates(env, rows, currency) {
  const needed = [...new Set(rows.map((r) => r.currency.trim()))];
  const pairs = [...new Set([...needed, currency])].filter((c) => c !== "EUR");
  if (pairs.length === 0) return {};

  const latest = await select(env, "fx_latest", {
    select: "quote,rate",
    base: "eq.EUR",
    quote: inList(pairs),
  });

  const perEur = { EUR: 1 };
  for (const row of latest) perEur[row.quote.trim()] = Number(row.rate);

  const target = perEur[currency];
  if (!target) return {};

  const out = {};
  for (const native of needed) {
    const from = perEur[native];
    if (from) out[native] = target / from;
  }
  return out;
}
