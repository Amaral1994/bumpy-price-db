// Symbol -> instrument resolution, shared by every endpoint that takes a {symbol}.
//
// `symbol` alone is not unique: the same ticker trades on several venues, and the same
// fund is a separate instrument per listing. A caller may therefore pass a bare symbol,
// the unambiguous `SYMBOL.MIC` form, a provider symbol, or the instrument's `slug`; a
// bare symbol that matches more than one listing is an error rather than an arbitrary
// pick.
//
// A ticker may also be an **alias**: a cross-listing of a fund we hold elsewhere, which
// has no prices of its own. `CSPX` (London) resolves to `SXR8.XETR` because they are one
// share class under one ISIN. Aliases are tried last and are always disclosed -- see
// `resolveAlias`.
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

  if (rows.length > 1) {
    const options = rows.map((r) => `${r.symbol}.${r.mic.trim()}`).join(", ");
    throw new ApiError(
      409,
      "ambiguous_symbol",
      `'${raw}' trades on several venues. Use one of: ${options}.`,
    );
  }
  if (rows.length === 1) return rows[0];

  // Only now the alias layer. Aliases are consulted LAST on purpose: a real listing has
  // prices of its own, so it must always win. `aliases.derive` refuses to emit a row that
  // would shadow a real (symbol, mic) and `check_db.py` asserts the live table holds none,
  // but ordering makes it true at the edge regardless of what the table contains -- three
  // independent guarantees, because an alias quietly outranking a real listing would send
  // a chart to a different fund.
  const aliased = await resolveAlias(env, symbol, mic);
  if (aliased) return aliased;

  throw notFound(`No instrument matches '${raw}'.`);
}

/**
 * Resolve through `alias_targets`: a ticker we do not hold, pointing at the one we do.
 *
 * A bare ticker may match several alias rows -- `CSPX` is a real listing on both London
 * and Amsterdam and we hold neither -- which is **not** ambiguous when they point at the
 * same instrument. Ambiguity is about the answer, not the number of rows, so the test is
 * on distinct targets.
 *
 * Returns the target instrument carrying `aliased_from`, which every endpoint must
 * disclose. The body of /v1/history is gzip passthrough (rule 10), so for that endpoint a
 * header is the only channel there is.
 */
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

async function resolveAlias(env, symbol, mic) {
  const rows = await aliasRows(env, "alias_targets", {
    select: `alias_symbol,alias_mic,${FIELDS}`,
    alias_symbol: `eq.${symbol}`,
    ...(mic ? { alias_mic: `eq.${mic}` } : {}),
    limit: 10,
  });
  if (rows.length === 0) return null;

  const targets = [...new Set(rows.map((r) => r.slug))];
  if (targets.length > 1) {
    const options = rows.map((r) => `${r.alias_symbol}.${r.alias_mic.trim()}`).join(", ");
    throw new ApiError(
      409,
      "ambiguous_symbol",
      `'${symbol}' is an alias for several instruments. Use one of: ${options}.`,
    );
  }
  const { alias_symbol, alias_mic, ...instrument } = rows[0];
  return {
    ...instrument,
    aliased_from: rows
      .map((r) => `${r.alias_symbol}.${r.alias_mic.trim()}`)
      .sort()
      .join(","),
  };
}

/** `VOD.XLON` -> ["VOD", "XLON"]; `BRK-B` -> ["BRK-B", null]. MICs are 4 uppercase chars. */
export function splitSymbol(raw) {
  const match = /^(.+)\.([A-Z]{4})$/.exec(raw);
  return match ? [match[1], match[2]] : [raw, null];
}
