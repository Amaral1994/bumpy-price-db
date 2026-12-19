// GET /v1/quotes?symbols=AAPL,VOD.XLON&currency=EUR
//
// Batch is the point: one call with 100 symbols costs the same as one with one, and the
// whole API shares a 100k/day ceiling. An unknown symbol lands in `missing` rather than
// failing the request -- a portfolio screen should render the 99 names it can.

import {
  CORS, TTL, badRequest, errorResponse, json, readCurrency, withCache,
} from "../../lib/http.js";
import { inList, select } from "../../lib/supabase.js";
import { splitSymbol } from "../../lib/instruments.js";

const MAX_SYMBOLS = 100;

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
    select:
      "id,slug,symbol,mic,currency,latest_quote(price,prev_close,change,change_pct,as_of,market_state,is_stale)",
    symbol: inList(bare),
    limit: MAX_SYMBOLS * 4,
  });

  const rate = currency === "native" ? null : await fxRates(env, rows, currency);

  const items = [];
  const seen = new Set();
  for (const requested of symbols) {
    const [symbol, mic] = splitSymbol(requested);
    const match = rows.find(
      (r) => r.symbol === symbol && (!mic || r.mic.trim() === mic),
    );
    const quote = match?.latest_quote;
    if (!match || !quote) continue;

    seen.add(requested);
    items.push(present(requested, match, quote, currency, rate));
  }

  return json(
    { items, missing: symbols.filter((s) => !seen.has(s)) },
    { ttl: TTL.quotes },
  );
}

/**
 * Convert via the stored EUR-base table. Prices are strings end to end everywhere else;
 * here they must become numbers to be multiplied, so the result is rounded back to six
 * decimal places -- the scale the schema stores -- rather than emitted as a raw float.
 */
function present(requested, instrument, quote, currency, rate) {
  const native = instrument.currency.trim();
  const factor = currency === "native" || currency === native ? null : rate?.[native];

  const convert = (value) => {
    if (value === null || value === undefined) return null;
    if (!factor) return value;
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
