// GET /v1/instruments?search=&exchange=&type=&limit=&cursor=
//
// Cursor pagination on `id`, not OFFSET: offsets re-scan and drift when rows are
// inserted between pages, and the seed grows.

import {
  CORS, TTL, badRequest, errorResponse, json, readLimit, rejectUnknown, withCache,
} from "../../lib/http.js";
import { select } from "../../lib/supabase.js";

const ALLOWED = ["search", "exchange", "type", "limit", "cursor"];

const FIELDS =
  "id,slug,symbol,name,type,mic,currency,country,first_date,last_date,is_active," +
  // A delisted instrument is still served -- its series is complete, not missing -- so
  // the app needs to be told, or it renders the last close as a current price.
  "is_delisted";

export async function onRequestOptions() {
  return new Response(null, { status: 204, headers: CORS });
}

export async function onRequestGet(context) {
  try {
    const url = new URL(context.request.url);
    rejectUnknown(url, ALLOWED, {
      offset: "Pages are cursor-based: follow next_cursor from the previous page.",
    });
    const limit = readLimit(url);
    const params = { select: FIELDS, order: "id.asc", limit: String(limit + 1) };

    const search = (url.searchParams.get("search") || "").trim();
    let safe = "";
    if (search) {
      if (search.length < 2) throw badRequest("'search' needs at least two characters.");
      safe = search.replace(/[%,()"\\]/g, " ").trim();
      if (!safe) throw badRequest("'search' contained no usable characters.");
      params.or = `(symbol.ilike.*${safe}*,name.ilike.*${safe}*)`;
    }

    const exchange = (url.searchParams.get("exchange") || "").trim().toUpperCase();
    if (exchange) {
      if (!/^[A-Z]{4}$/.test(exchange)) {
        throw badRequest(`'exchange' must be a 4-letter MIC, got '${exchange}'.`);
      }
      params.mic = `eq.${exchange}`;
    }

    const type = (url.searchParams.get("type") || "").trim().toLowerCase();
    if (type) {
      if (type !== "stock" && type !== "etf") {
        throw badRequest(`'type' must be 'stock' or 'etf', got '${type}'.`);
      }
      params.type = `eq.${type}`;
    }

    const cursor = url.searchParams.get("cursor");
    if (cursor) {
      if (!/^\d+$/.test(cursor)) throw badRequest("'cursor' is not one we issued.");
      params.id = `gt.${cursor}`;
    }

    return await withCache(context, TTL.instruments, async () => {
      const rows = await select(context.env, "instruments", params);
      // One row beyond the page tells us whether another page exists, without a count().
      const page = rows.slice(0, limit);
      const items = page.map(present);
      const next = rows.length > limit ? String(page[page.length - 1].id) : null;

      // Aliases have to surface here or they are undiscoverable: search is the app's only
      // discovery path, and a holder looking for CSPX has no way to learn that SXR8 is the
      // same fund. Appended rather than merged, and only on the first page, because the
      // cursor orders on `instruments.id` and an alias has no place in that sequence --
      // an alias is a discovery aid, not a catalogue row.
      if (search && !cursor) {
        // Keyed on symbol AND slug. On symbol alone, two aliases of the same ticker
        // pointing at *different* funds would collapse to whichever came back first --
        // the failure this codebase has now hit four times. On slug alone, CSPX appears
        // twice, once per alias venue, which is what shipped on 27 Dec 2026.
        const seen = new Set(items.map((i) => `${i.symbol}|${i.slug}`));
        for (const alias of await searchAliases(context.env, safe, exchange, type)) {
          if (items.length >= limit) break;
          if (seen.has(alias.key)) continue;
          items.push(alias.item);
          seen.add(alias.key);
        }
      }

      return json({ items, next_cursor: next }, { ttl: TTL.instruments });
    });
  } catch (err) {
    return errorResponse(err);
  }
}

/**
 * Alias rows matching a search term.
 *
 * Every field except `symbol` describes **what is served**; `symbol` is the ticker that
 * matched and `aliased_from` names it with its venue. So CSPX comes back as
 * `{symbol: "CSPX", mic: "XETR", slug: "bbg000qxm7s8-xetr", currency: "EUR",
 * aliased_from: "CSPX.XLON"}` -- the app can chart it straight from `slug`, and nothing
 * in the row implies we hold a London line.
 *
 * `exchange` filters on the **alias's** venue, which is the one the caller typed. Filtering
 * on the target's would be useless: someone restricting a search to XLON is looking for
 * London tickers, and every alias answering that would have a target somewhere else.
 */
/**
 * Alias search rows, or none if the alias table is not there yet.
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

async function searchAliases(env, safe, exchange, type) {
  const rows = await aliasRows(env, "alias_targets", {
    select:
      "alias_symbol,alias_mic,id,slug,symbol,name,type,mic,currency,country," +
      "first_date,last_date,is_active,is_delisted",
    alias_symbol: `ilike.*${safe}*`,
    ...(exchange ? { alias_mic: `eq.${exchange}` } : {}),
    ...(type ? { type: `eq.${type}` } : {}),
    order: "alias_symbol.asc",
    limit: "20",
  });
  // One entry per (ticker, target), not per alias row: CSPX is a real listing on both
  // London and Amsterdam and we hold neither, so it arrives as two rows that agree on
  // the answer. They are one search result whose `aliased_from` names both venues.
  const grouped = new Map();
  for (const row of rows) {
    const key = `${row.alias_symbol}|${row.slug}`;
    const entry = grouped.get(key) || { key, row, venues: [] };
    entry.venues.push(`${row.alias_symbol}.${row.alias_mic.trim()}`);
    grouped.set(key, entry);
  }

  return [...grouped.values()].map(({ key, row, venues }) => ({
    key,
    slug: row.slug,
    symbol: row.alias_symbol,
    item: {
      ...present(row),
      symbol: row.alias_symbol,
      aliased_from: [...venues].sort().join(","),
    },
  }));
}

function present(row) {
  return {
    symbol: row.symbol,
    slug: row.slug,
    name: row.name,
    type: row.type,
    mic: row.mic.trim(),
    currency: row.currency.trim(),
    country: row.country?.trim() ?? null,
    first_date: row.first_date,
    last_date: row.last_date,
    is_active: row.is_active,
    is_delisted: row.is_delisted,
  };
}
