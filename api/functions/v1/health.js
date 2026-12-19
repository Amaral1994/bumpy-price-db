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
      select: "mic,instruments,last_trade_date,stale_quotes",
      order: "mic.asc",
    }),
  ]);

  const latestPerJob = new Map();
  for (const run of jobs) if (!latestPerJob.has(run.job)) latestPerJob.set(run.job, run);

  const markets = freshness.map((f) => ({
    mic: f.mic.trim(),
    instruments: f.instruments,
    last_trade_date: f.last_trade_date,
    stale_quotes: f.stale_quotes,
  }));

  const cutoff = isoDaysAgo(STALE_DAYS);
  const behind = markets.filter((f) => f.last_trade_date < cutoff);
  const failedJobs = [...latestPerJob.values()].filter((r) => r.status === "failed");
  const stale = markets.reduce((n, f) => n + f.stale_quotes, 0);
  const total = markets.reduce((n, f) => n + f.instruments, 0);

  const degraded = behind.length > 0 || failedJobs.length > 0;

  return json(
    {
      status: degraded ? "degraded" : "ok",
      generated_at: new Date().toISOString(),
      instruments: total,
      stale_quotes: stale,
      markets_behind: behind.map((f) => f.mic),
      jobs: [...latestPerJob.values()].sort((a, b) => a.job.localeCompare(b.job)),
      freshness: markets,
    },
    { ttl: TTL.health },
  );
}

function isoDaysAgo(days) {
  const d = new Date();
  d.setUTCDate(d.getUTCDate() - days);
  return d.toISOString().slice(0, 10);
}
