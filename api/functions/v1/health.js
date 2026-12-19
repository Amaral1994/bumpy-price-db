// GET /v1/health
//
// Freshness per market and the last run of each job. Deliberately cheap: three small
// reads, cached 30 s, so a monitor polling it cannot itself consume the request budget.

import { CORS, TTL, errorResponse, json, withCache } from "../../lib/http.js";
import { select } from "../../lib/supabase.js";

// A market that has not printed a close in this long on a weekday is behind, not quiet.
const STALE_DAYS = 4;

export async function onRequestOptions() {
  return new Response(null, { status: 204, headers: CORS });
}

export async function onRequestGet(context) {
  try {
    return await withCache(context, TTL.health, () => health(context.env));
  } catch (err) {
    return errorResponse(err);
  }
}

async function health(env) {
  // market_freshness is a grouped view, not the instruments table. PostgREST caps rows at
  // 1,000 server-side, so scanning instruments under-counted the universe and computed
  // freshness from a truncated sample -- in the one endpoint whose job is spotting
  // staleness. Fifteen rows also cost far less of the 10 ms budget.
  const [jobs, freshness] = await Promise.all([
    select(env, "job_runs", {
      select: "job,status,started_at,finished_at,items_ok,items_failed,rows_written",
      order: "started_at.desc",
      limit: "20",
    }),
    select(env, "market_freshness", {
      select:
        "mic,instruments,oldest_last_date,newest_last_date,instruments_behind,stale_quotes",
      order: "mic.asc",
    }),
  ]);

  const latestPerJob = new Map();
  for (const run of jobs) if (!latestPerJob.has(run.job)) latestPerJob.set(run.job, run);

  const markets = freshness.map((f) => ({
    mic: f.mic.trim(),
    instruments: f.instruments,
    // The stalest instrument, not the freshest: a venue is only as current as its worst
    // line. Grouping on max let XETR read "18 Dec" on 13 instruments out of 342.
    oldest_last_date: f.oldest_last_date,
    newest_last_date: f.newest_last_date,
    instruments_behind: f.instruments_behind,
    stale_quotes: f.stale_quotes,
  }));

  const { behind, stale, total, lagging } = summarise(markets, isoDaysAgo(STALE_DAYS));
  const failedJobs = [...latestPerJob.values()].filter((r) => r.status === "failed");
  const degraded = behind.length > 0 || failedJobs.length > 0;

  return json(
    {
      status: degraded ? "degraded" : "ok",
      generated_at: new Date().toISOString(),
      instruments: total,
      stale_quotes: stale,
      instruments_behind: lagging,
      markets_behind: behind.map((f) => f.mic),
      jobs: [...latestPerJob.values()].sort((a, b) => a.job.localeCompare(b.job)),
      freshness: markets,
    },
    { ttl: TTL.health },
  );
}

// Exported only so the freshness rule can be pinned by a test. Two releases running, this
// endpoint reported health it could not actually see -- first a truncated 1,000-row sample,
// then an aggregate (max over last_date) that could only ever flatter the picture. A plain
// function with a test is cheaper than reading the filter correctly a third time.
export function summarise(markets, cutoff) {
  return {
    // The *stalest* instrument decides whether a venue is behind.
    behind: markets.filter((f) => f.oldest_last_date < cutoff),
    stale: markets.reduce((n, f) => n + f.stale_quotes, 0),
    total: markets.reduce((n, f) => n + f.instruments, 0),
    // Reported, never alarmed on: see the note at the call site.
    lagging: markets.reduce((n, f) => n + f.instruments_behind, 0),
  };
}

function isoDaysAgo(days) {
  const d = new Date();
  d.setUTCDate(d.getUTCDate() - days);
  return d.toISOString().slice(0, 10);
}
