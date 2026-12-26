// GET /v1/history/{symbol}
//
// The hot path, and the one rule 10 is about. The series lives in R2 as two raw deflate
// fragments -- `full` (history to the end of last year) and `recent` (the current year).
// Each ends at a Z_SYNC_FLUSH boundary with no final block, so this function frames them
// as **one gzip member** by emitting twenty constant-ish bytes around them: a 10-byte
// header, the two bodies, a 2-byte final block, and an 8-byte trailer copied out of the
// manifest. Nothing is decompressed and no price is parsed, so CPU stays flat regardless
// of how many decades the instrument has.
//
// It used to concatenate two standalone gzip members, which RFC 1952 permits and HTTP
// clients do not reliably honour: measured 20 Dec 2026, Chromium decoded only the first
// member and dropped the current year **without an error**. One member removes the
// question. See `src/pricedb/history.py` for the writer's side of the contract.
//
// Rule 9: this never reads Postgres for the bars. Only the manifest, which is in R2 too.
//
// A requested ticker may be an alias for a cross-listing we hold elsewhere, in which case
// `x-aliased-from` names what was asked for. `x-currency` then reports the **target's**
// currency, which is the one thing about aliasing a client must not miss.

import {
  CORS, STORED_ENCODING, TTL, errorResponse, json, notFound, readCurrency, readDate,
  rejectUnknown, withCache,
} from "../../../lib/http.js";

export async function onRequestOptions() {
  return new Response(null, { status: 204, headers: CORS });
}

export async function onRequestGet(context) {
  try {
    const url = new URL(context.request.url);
    const currency = readCurrency(url);
    rejectUnknown(url, ["currency", "from", "to"], {
      adjusted: "Every row already carries both: element 4 is close, element 5 is adj_close.",
    });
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

  const instrument = await resolveInstrument(env, symbol);
  const slug = instrument.slug;
  const manifest = await readManifest(env, slug);

  // A request for the instrument's own currency is served from `native`. The backfill
  // skips a conversion to the currency a series is already in, so a USD-native
  // instrument stores no USD file -- and `/v1/history/AAPL?currency=USD` 404'd with
  // "has no USD series", which is the most natural request in the system. Asking for
  // dollars and being told dollars are unavailable is a wrong answer, not a strict one.
  const stored = variantName(manifest, currency);
  const variant = manifest.variants?.[stored];
  if (!variant) {
    throw notFound(
      `'${symbol}' has no ${currency} series. Available: ` +
        `${available(manifest).join(", ")}.`,
    );
  }

  const [full, recent] = await Promise.all([
    env.HISTORY.get(variant.full.key),
    env.HISTORY.get(variant.recent.key),
  ]);
  if (!full && !recent) throw notFound(`No stored history for '${symbol}' in ${currency}.`);

  // A schema-2 variant records the gzip trailer for full+recent. Its absence means the
  // instrument has not been re-backfilled yet and its parts are still whole gzip members,
  // which must be served the old way -- the manifest is written last, so a variant is
  // never half-migrated. This branch can go once no schema-1 manifest remains.
  const framed = Number.isInteger(variant.crc32) && Number.isInteger(variant.isize);
  if (framed && (!full || !recent)) {
    // Both parts are always written together, so one missing means the manifest and the
    // bucket disagree. Serving the other alone would hand the client a CRC failure.
    throw notFound(`Stored history for '${symbol}' in ${currency} is incomplete.`);
  }

  const body = framed
    ? frame(full, recent, trailer(variant.crc32, variant.isize))
    : concat(full, recent);
  // Keyed on the variant actually served, so ?currency=USD and ?currency=native on a
  // USD instrument share one cache entry instead of racing two identical bodies.
  const etag = `W/"${slug}-${stored}-${variant.last_date}-${variant.rows}"`;

  return new Response(body, {
    headers: {
      "content-type": "application/x-ndjson; charset=utf-8",
      // NOT `content-encoding` -- the runtime would compress these bytes a second time.
      // `withCache` reseals this into `content-encoding: gzip` with `encodeBody:
      // "manual"`, which is the only combination that passes stored gzip through intact.
      [STORED_ENCODING]: "gzip",
      "cache-control": `public, max-age=${ttlFor(new Date())}`,
      etag,
      // Each variant has its own first_date: converted series cannot start before the
      // FX data does (1999-01-04), so this is NOT a property of the instrument.
      "x-first-date": variant.first_date ?? "",
      "x-last-date": variant.last_date ?? "",
      // How many rows the stored series holds. A client MUST check this against the
      // number it parsed: the body is two concatenated gzip members (RFC 1952) and some
      // HTTP stacks decode only the first, which drops the current year **silently**.
      // Measured 20 Dec 2026 on MSFT (10,272 rows): Node/undici returns all of them,
      // Chromium returns 10,029 with no error, curl returns 10,029 and exits 23.
      "x-rows": String(variant.rows ?? ""),
      // The ISO code of what is in the body. The native variant records the literal
      // string "native", which is not a currency -- report the real code instead, so a
      // client never has to ask a second endpoint what "native" meant.
      "x-currency": isoCurrency(manifest, variant, stored),
      "x-variant": stored,
      "x-source": manifest.source ?? "",
      // Disclosure is not optional. When the ticker asked for is a cross-listing we do
      // not hold, the series returned is the one we do -- a different venue, and for
      // `currency=native` a different currency. The body is stored gzip passed through
      // untouched (rule 10), so a header is the only channel there is.
      ...(instrument.aliased_from
        ? { "x-aliased-from": instrument.aliased_from }
        : {}),
      ...CORS,
    },
  });
}

/** Which stored variant answers a request for `currency`. */
export function variantName(manifest, currency) {
  if (currency === "native") return "native";
  if (manifest.variants?.[currency]) return currency;
  const native = (manifest.native_currency || "").trim().toUpperCase();
  return currency === native ? "native" : currency;
}

/** What a caller can usefully ask for, including the native code as an alias. */
export function available(manifest) {
  const names = Object.keys(manifest.variants || {});
  const native = (manifest.native_currency || "").trim().toUpperCase();
  if (native && names.includes("native") && !names.includes(native)) names.push(native);
  return names.sort();
}

export function isoCurrency(manifest, variant, stored) {
  if (stored === "native") {
    return (manifest.native_currency || "").trim().toUpperCase() || "native";
  }
  return variant.currency ?? stored;
}

// A gzip header with no name, no mtime, OS=unknown. Identical for every series.
const GZIP_HEADER = new Uint8Array([0x1f, 0x8b, 8, 0, 0, 0, 0, 0, 0, 3]);

/** The ten bytes that close a gzip member: a final empty block, then CRC32 and size. */
export function trailer(crc32, isize) {
  const out = new Uint8Array(10);
  out[0] = 0x03; // BFINAL=1, fixed Huffman, immediate end-of-block
  out[1] = 0x00;
  const view = new DataView(out.buffer);
  view.setUint32(2, crc32 >>> 0, true); // little-endian, per RFC 1952
  view.setUint32(6, isize >>> 0, true);
  return out;
}

/**
 * Wrap the two deflate fragments in gzip framing, as a stream.
 *
 * Twenty bytes of work and two pipes. The fragment bodies are never read into memory and
 * never pass through the CPU, which is what keeps this inside the 10 ms budget for a
 * series of any length.
 */
function frame(full, recent, tail) {
  const { readable, writable } = new IdentityTransformStream();
  (async () => {
    // getWriter() and pipeTo() both lock the writable, so the lock is handed back
    // between them. Not awaited: the response is already on its way out.
    const head = writable.getWriter();
    await head.write(GZIP_HEADER);
    head.releaseLock();
    await full.body.pipeTo(writable, { preventClose: true });
    await recent.body.pipeTo(writable, { preventClose: true });
    const end = writable.getWriter();
    await end.write(tail);
    await end.close();
  })();
  return readable;
}

/** Join two standalone gzip members. Schema 1 only -- see the note at the call site. */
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

async function resolveInstrument(env, symbol) {
  const { resolve } = await import("../../../lib/instruments.js");
  return await resolve(env, symbol);
}
