// GET /v1/fx?base=USD&quote=EUR[&date=|&from=&to=]
//
// Stored rates are EUR-base, so anything else is a cross. Rates exist for trading days
// only: a weekend or holiday resolves to the most recent prior date, and `as_of` names
// the date actually used rather than echoing what was asked for.

import {
  CORS, TTL, badRequest, errorResponse, json, notFound, readDate, requireParam, withCache,
} from "../../lib/http.js";
import { inList, select } from "../../lib/supabase.js";

const ISO_4217 = /^[A-Z]{3}$/;

export async function onRequestOptions() {
  return new Response(null, { status: 204, headers: CORS });
}

export async function onRequestGet(context) {
  try {
    const url = new URL(context.request.url);
    const base = readCode(url, "base");
    const quote = readCode(url, "quote");
    const on = readDate(url, "date");
    const from = readDate(url, "from");
    const to = readDate(url, "to");

    if (on && (from || to)) {
      throw badRequest("Use either 'date' or 'from'/'to', not both.");
    }
    if (base === quote) {
      throw badRequest("'base' and 'quote' are the same currency.");
    }

    return await withCache(context, TTL.fx, () =>
      from || to
        ? series(context.env, base, quote, from, to)
        : single(context.env, base, quote, on),
    );
  } catch (err) {
    return errorResponse(err);
  }
}

function readCode(url, name) {
  const value = requireParam(url, name).toUpperCase();
  if (!ISO_4217.test(value)) {
    throw badRequest(`'${name}' must be a 3-letter ISO 4217 code, got '${value}'.`);
  }
  return value;
}

/** EUR-base legs for one date, forward-filled: `lte` + descending + limit 1. */
async function legOn(env, code, on) {
  if (code === "EUR") return { rate_date: on, rate: "1" };
  const params = {
    select: "rate_date,rate::text",
    base: "eq.EUR",
    quote: `eq.${code}`,
    order: "rate_date.desc",
    limit: "1",
  };
  if (on) params.rate_date = `lte.${on}`;
  const rows = await select(env, "fx_daily", params);
  return rows[0] ?? null;
}

async function single(env, base, quote, on) {
  const [baseLeg, quoteLeg] = await Promise.all([
    legOn(env, base, on),
    legOn(env, quote, on),
  ]);
  if (!baseLeg || !quoteLeg) {
    throw notFound(`No rate for ${base}/${quote}${on ? ` on or before ${on}` : ""}.`);
  }

  // The effective date is the older of the two legs: a cross is only as current as its
  // least recent side, and claiming otherwise would overstate freshness. The EUR leg is
  // synthetic (rate 1, no row) and carries no date, so it must be excluded rather than
  // compared -- `"2026-12-18" < null` is false, which silently produced as_of: null.
  const dates = [baseLeg.rate_date, quoteLeg.rate_date].filter(Boolean).sort();
  const asOf = dates[0] ?? null;

  return json(
    {
      base,
      quote,
      date: on ?? asOf,
      as_of: asOf,
      rate: cross(baseLeg.rate, quoteLeg.rate),
    },
    { ttl: TTL.fx },
  );
}

async function series(env, base, quote, from, to) {
  const codes = [base, quote].filter((c) => c !== "EUR");
  const params = {
    select: "quote,rate_date,rate::text",
    base: "eq.EUR",
    quote: inList(codes),
    order: "rate_date.asc",
    limit: "5000",
  };
  // Two bounds on one column need PostgREST's `and=` form: the parameter map holds one
  // value per key, so `rate_date=gte..` and `rate_date=lte..` cannot both be set.
  const bounds = [];
  if (from) bounds.push(`rate_date.gte.${from}`);
  if (to) bounds.push(`rate_date.lte.${to}`);
  if (bounds.length) params.and = `(${bounds.join(",")})`;

  const rows = await select(env, "fx_daily", params);

  const byDate = new Map();
  for (const row of rows) {
    const entry = byDate.get(row.rate_date) || {};
    entry[row.quote.trim()] = row.rate;
    byDate.set(row.rate_date, entry);
  }

  const items = [];
  for (const [date, legs] of [...byDate.entries()].sort()) {
    const baseRate = base === "EUR" ? "1" : legs[base];
    const quoteRate = quote === "EUR" ? "1" : legs[quote];
    // A date missing either leg is omitted rather than interpolated: inventing a rate
    // for a day one side did not trade is worse than a gap the client can see.
    if (baseRate && quoteRate) items.push({ date, rate: cross(baseRate, quoteRate) });
  }

  return json({ base, quote, items }, { ttl: TTL.fx });
}

/** quote-per-EUR / base-per-EUR, at the 10 dp the schema stores. */
function cross(baseRate, quoteRate) {
  return (Number(quoteRate) / Number(baseRate)).toFixed(10);
}
