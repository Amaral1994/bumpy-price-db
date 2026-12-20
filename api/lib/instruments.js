// Symbol -> instrument resolution, shared by every endpoint that takes a {symbol}.
//
// `symbol` alone is not unique: the same ticker trades on several venues, and the same
// fund is a separate instrument per listing. A caller may therefore pass a bare symbol,
// the unambiguous `SYMBOL.MIC` form, a provider symbol, or the instrument's `slug`; a
// bare symbol that matches more than one listing is an error rather than an arbitrary
// pick.
//
// Prefer the slug. It is the only identifier guaranteed stable for the life of the
// instrument, it needs no venue suffix, and it can never be ambiguous.

import { ApiError, notFound } from "./http.js";
import { select } from "./supabase.js";

const FIELDS =
  "id,slug,symbol,yahoo_symbol,name,type,mic,currency,price_unit,country,timezone," +
  "first_date,last_date";

/**
 * `{compositeFIGI}-{MIC}`, lowercased -- the immutable identifier from rule 4.
 *
 * A FIGI is always `BBG` + 9 alphanumerics, so this shape cannot collide with a ticker:
 * no exchange issues a symbol containing a hyphen after twelve leading FIGI characters.
 * That makes it safe to test first and resolve without a venue, which is the point --
 * callers holding a slug have the one identifier that never changes.
 */
export const SLUG_FORM = /^bbg[0-9a-z]{9}-[a-z]{4}$/;

export async function resolve(env, raw) {
  // Slug first: it is unambiguous, needs no MIC suffix, and cannot be mistaken for a
  // ticker. Case-folded because the stored form is lowercase and a caller echoing a
  // FIGI from OpenFIGI will have it uppercase.
  const slug = raw.toLowerCase();
  if (SLUG_FORM.test(slug)) {
    const bySlug = await select(env, "instruments", {
      select: FIELDS,
      slug: `eq.${slug}`,
      limit: 1,
    });
    if (bySlug.length === 1) return bySlug[0];
    throw notFound(`No instrument matches '${raw}'.`);
  }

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
