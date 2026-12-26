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
    if (search) {
      if (search.length < 2) throw badRequest("'search' needs at least two characters.");
      const safe = search.replace(/[%,()"\\]/g, " ").trim();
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
      return json(
        {
          items: page.map(present),
          next_cursor: rows.length > limit ? String(page[page.length - 1].id) : null,
        },
        { ttl: TTL.instruments },
      );
    });
  } catch (err) {
    return errorResponse(err);
  }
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
