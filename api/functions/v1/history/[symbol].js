// GET /v1/history/{symbol}
//
// The hot path, and the one rule 10 is about. The series lives in R2 as two gzip members
// -- `full` (history to the end of last year) and `recent` (the current year). Because
// concatenated gzip members are themselves a valid gzip stream (RFC 1952), both bodies
// are streamed back to back **without decompressing either one**. The edge never parses
// a price, and CPU stays flat regardless of how many decades the instrument has.
//
// Rule 9: this never reads Postgres for the bars. Only the manifest, which is in R2 too.

import {
  CORS, TTL, errorResponse, json, notFound, readCurrency, readDate, withCache,
} from "../../../lib/http.js";

export async function onRequestOptions() {
  return new Response(null, { status: 204, headers: CORS });
}

export async function onRequestGet(context) {
  try {
    const url = new URL(context.request.url);
    const currency = readCurrency(url);
    const from = readDate(url, "from");
    const to = readDate(url, "to");

    // A date filter would force decompressing and re-encoding the stream, which is
    // exactly what 10 ms of CPU cannot pay for. Say so instead of doing it slowly.
    if (from || to) {
      return json(
        {
          error: "unsupported_parameter",
          message:
            "from/to are not applied server-side: the series is streamed as stored gzip " +
            "bytes and filtering it would require decompression. Filter client-side, or " +
            "use x-first-date/x-last-date to decide whether to fetch at all.",
          status: 400,
        },
        { status: 400 },
      );
    }

    return await withCache(context, ttlFor(new Date()), () =>
      stream(context, url, currency),
    );
  } catch (err) {
    return errorResponse(err);
  }
}

/** Outside market hours the series cannot change, so hold it six times longer. */
export function ttlFor(now) {
  const hour = now.getUTCHours();
  const weekday = now.getUTCDay() >= 1 && now.getUTCDay() <= 5;
  const trading = weekday && hour >= 8 && hour < 22;
  return trading ? TTL.history : TTL.historyClosed;
}

async function stream(context, url, currency) {
  const { env, params } = context;
  const symbol = decodeURIComponent(params.symbol);

  const slug = await slugFor(env, symbol);
  const manifest = await readManifest(env, slug);
  const variant = manifest.variants?.[currency];
  if (!variant) {
    throw notFound(
      `'${symbol}' has no ${currency} series. Available: ` +
        `${Object.keys(manifest.variants || {}).join(", ")}.`,
    );
  }

  const [full, recent] = await Promise.all([
    env.HISTORY.get(variant.full.key),
    env.HISTORY.get(variant.recent.key),
  ]);
  if (!full && !recent) throw notFound(`No stored history for '${symbol}' in ${currency}.`);

  const body = concat(full, recent);
  const etag = `W/"${slug}-${currency}-${variant.last_date}-${variant.rows}"`;

  return new Response(body, {
    headers: {
      "content-type": "application/x-ndjson; charset=utf-8",
      "content-encoding": "gzip",
      "cache-control": `public, max-age=${ttlFor(new Date())}`,
      etag,
      // Each variant has its own first_date: converted series cannot start before the
      // FX data does (1999-01-04), so this is NOT a property of the instrument.
      "x-first-date": variant.first_date ?? "",
      "x-last-date": variant.last_date ?? "",
      "x-currency": variant.currency ?? currency,
      "x-source": manifest.source ?? "",
      ...CORS,
    },
  });
}

/** Join two gzip members into one stream, copying no bytes through the CPU. */
function concat(full, recent) {
  if (!full) return recent.body;
  if (!recent) return full.body;

  const { readable, writable } = new IdentityTransformStream();
  // Not awaited: piping proceeds while the response is already being sent.
  (async () => {
    await full.body.pipeTo(writable, { preventClose: true });
    await recent.body.pipeTo(writable);
  })();
  return readable;
}

async function readManifest(env, slug) {
  const object = await env.HISTORY.get(`history/${slug}/manifest.json`);
  if (!object) throw notFound(`No stored history for '${slug}'.`);
  return object.json();
}

async function slugFor(env, symbol) {
  const { resolve } = await import("../../../lib/instruments.js");
  return (await resolve(env, symbol)).slug;
}
