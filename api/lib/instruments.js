// Symbol -> instrument resolution, shared by every endpoint that takes a {symbol}.
//
// `symbol` alone is not unique: the same ticker trades on several venues, and the same
// fund is a separate instrument per listing. A caller may therefore pass either a bare
// symbol or the unambiguous `SYMBOL.MIC` form, and a bare symbol that matches more than
// one listing is an error rather than an arbitrary pick.

import { ApiError, notFound } from "./http.js";
import { select } from "./supabase.js";

const FIELDS =
  "id,slug,symbol,yahoo_symbol,name,type,mic,currency,price_unit,country,timezone," +
  "first_date,last_date";

export async function resolve(env, raw) {
  const [symbol, mic] = splitSymbol(raw);

  let rows = await select(env, "instruments", {
    select: FIELDS,
    symbol: `eq.${symbol}`,
    ...(mic ? { mic: `eq.${mic}` } : {}),
    limit: 5,
  });

  // `splitSymbol` only recognises a 4-letter MIC suffix, so a provider symbol like
  // ULVR.L or BMW.DE falls through as a bare symbol and matches nothing. /v1/quotes
  // already accepts those (the brief's own examples use them), so /v1/history 404ing on
  // a symbol the app just got a working quote for was a split-brain in one API: the
  // chart broke for a ticker the quote list had rendered fine.
  //
  // A second query rather than an or-filter: it costs one extra subrequest only when the
  // first misses, and keeps the ambiguity rule below reading plainly.
  if (rows.length === 0) {
    rows = await select(env, "instruments", {
      select: FIELDS,
      yahoo_symbol: `eq.${raw}`,
      limit: 5,
    });
  }

  if (rows.length === 0) {
    throw notFound(`No instrument matches '${raw}'.`);
  }
  if (rows.length > 1) {
    const options = rows.map((r) => `${r.symbol}.${r.mic.trim()}`).join(", ");
    throw new ApiError(
      409,
      "ambiguous_symbol",
      `'${raw}' trades on several venues. Use one of: ${options}.`,
    );
  }
  return rows[0];
}

/** `VOD.XLON` -> ["VOD", "XLON"]; `BRK-B` -> ["BRK-B", null]. MICs are 4 uppercase chars. */
export function splitSymbol(raw) {
  const match = /^(.+)\.([A-Z]{4})$/.exec(raw);
  return match ? [match[1], match[2]] : [raw, null];
}
