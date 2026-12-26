// GET /v1/intraday/{symbol}
//
// 30-minute bars, last 5 days, native currency. Timestamps are UTC, as stored: the table
// has one primary key across every venue, so exchange-local times would not be ordered.

import {
  CORS, TTL, errorResponse, json, rejectUnknown, withCache,
} from "../../../lib/http.js";
import { resolve } from "../../../lib/instruments.js";
import { select } from "../../../lib/supabase.js";

export async function onRequestOptions() {
  return new Response(null, { status: 204, headers: CORS });
}

export async function onRequestGet(context) {
  try {
    rejectUnknown(new URL(context.request.url), []);
    const symbol = decodeURIComponent(context.params.symbol);
    return await withCache(context, TTL.intraday, async () => {
      const instrument = await resolve(context.env, symbol);
      const bars = await select(context.env, "intraday_bars", {
        // ::text for the same reason as /v1/quotes: decimal strings on the wire.
        select: "ts,open::text,high::text,low::text,close::text,volume",
        instrument_id: `eq.${instrument.id}`,
        order: "ts.asc",
        limit: "1000",
      });

      return json(
        {
          symbol: instrument.symbol,
          slug: instrument.slug,
          currency: instrument.currency.trim(),
          timezone: instrument.timezone,
          // Disclosure is not optional: the caller asked for a ticker we do not hold
          // and is being served a different venue's listing of the same fund. `currency`
          // above is the target's, not the alias's.
          ...(instrument.aliased_from ? { aliased_from: instrument.aliased_from } : {}),
          bars: bars.map((b) => ({
            ts: b.ts,
            o: b.open,
            h: b.high,
            l: b.low,
            c: b.close,
            v: b.volume,
          })),
        },
        { ttl: TTL.intraday },
      );
    });
  } catch (err) {
    return errorResponse(err);
  }
}
