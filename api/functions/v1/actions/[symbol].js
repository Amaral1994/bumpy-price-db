// GET /v1/actions/{symbol}?kind=split|dividend|all&from=&to=
//
// Splits and dividends for one instrument, oldest first.
//
// This exists because the daily series carries RAW closes. A 4-for-1 split is a 4x cliff
// in that series and nothing in the row explains it, so a client that assumes adjusted
// prices renders a crash that never happened. `adj_close` (element 5 of a history row) is
// the provider's own adjusted series; these rows are the events behind it, so a client
// can adjust quantities instead of prices -- which is what a portfolio ledger needs.
//
// Postgres, not R2: the whole universe is ~110k rows and a client wants one instrument's
// handful, which is the opposite shape to the history files.

import {
  CORS, TTL, badRequest, errorResponse, json, readDate, rejectUnknown, withCache,
} from "../../../lib/http.js";
import { resolve } from "../../../lib/instruments.js";
import { select } from "../../../lib/supabase.js";

const KINDS = new Set(["split", "dividend", "all"]);

export async function onRequestOptions() {
  return new Response(null, { status: 204, headers: CORS });
}

export async function onRequestGet(context) {
  try {
    const url = new URL(context.request.url);
    rejectUnknown(url, ["kind", "from", "to"]);

    const kind = (url.searchParams.get("kind") || "all").toLowerCase();
    if (!KINDS.has(kind)) {
      throw badRequest(`'kind' must be split, dividend or all (got '${kind}').`);
    }
    const from = readDate(url, "from");
    const to = readDate(url, "to");

    const symbol = decodeURIComponent(context.params.symbol);

    return await withCache(context, TTL.actions, async () => {
      const instrument = await resolve(context.env, symbol);
      const params = {
        // ::text for the same reason as every other price column -- a ratio of 1/3 and a
        // dividend in cents both lose precision as a JSON number.
        select: "kind,ex_date,ratio::text,amount::text,currency",
        instrument_id: `eq.${instrument.id}`,
        order: "ex_date.asc",
        limit: "1000",
      };
      if (kind !== "all") params.kind = `eq.${kind}`;
      // One key per column in a flat object, so two bounds on ex_date would collide.
      // PostgREST's `and=(...)` takes both, and reads the same for one bound or none.
      const bounds = [];
      if (from) bounds.push(`ex_date.gte.${from}`);
      if (to) bounds.push(`ex_date.lte.${to}`);
      if (bounds.length) params.and = `(${bounds.join(",")})`;

      const rows = await select(context.env, "corporate_actions", params);
      return json(
        {
          symbol: instrument.symbol,
          slug: instrument.slug,
          currency: instrument.currency,
          // Disclosure is not optional: the caller asked for a ticker we do not hold
          // and is being served a different venue's listing of the same fund. `currency`
          // above is the target's, not the alias's.
          ...(instrument.aliased_from ? { aliased_from: instrument.aliased_from } : {}),
          actions: rows.map(present),
        },
        { ttl: TTL.actions },
      );
    });
  } catch (err) {
    return errorResponse(err);
  }
}

/** Splits carry a ratio and no currency; dividends the reverse. Emit only what applies. */
export function present(row) {
  return row.kind === "split"
    ? { kind: "split", ex_date: row.ex_date, ratio: row.ratio }
    : {
        kind: "dividend",
        ex_date: row.ex_date,
        amount: row.amount,
        currency: row.currency,
      };
}
