// Symbol -> instrument resolution, shared by every endpoint that takes a {symbol}.
//
// `symbol` alone is not unique: the same ticker trades on several venues, and the same
// fund is a separate instrument per listing. A caller may therefore pass either a bare
// symbol or the unambiguous `SYMBOL.MIC` form, and a bare symbol that matches more than
// one listing is an error rather than an arbitrary pick.

import { ApiError, notFound } from "./http.js";
import { select } from "./supabase.js";

const FIELDS =
  "id,slug,symbol,name,type,mic,currency,price_unit,country,timezone,first_date,last_date";

export async function resolve(env, raw) {
  const [symbol, mic] = splitSymbol(raw);

  const rows = await select(env, "instruments", {
    select: FIELDS,
    symbol: `eq.${symbol}`,
    ...(mic ? { mic: `eq.${mic}` } : {}),
    limit: 5,
  });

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
