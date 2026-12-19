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
  const [jobs, instruments, quotes] = await Promise.all([
    select(env, "job_runs", {
      select: "job,status,started_at,finished_at,items_ok,items_failed,rows_written",
      order: "started_at.desc",
      limit: "20",
    }),
    select(env, "instruments", {
      select: "mic,last_date",
      last_date: "not.is.null",
      limit: "5000",
    }),
    select(env, "latest_quote", { select: "instrument_id,is_stale", limit: "5000" }),
  ]);

  const latestPerJob = new Map();
  for (const run of jobs) if (!latestPerJob.has(run.job)) latestPerJob.set(run.job, run);

  const perMic = new Map();
  for (const row of instruments) {
    const mic = row.mic.trim();
    const current = perMic.get(mic);
    if (!current || row.last_date > current.last_trade_date) {
      perMic.set(mic, { mic, last_trade_date: row.last_date, instruments: 0 });
    }
  }
  for (const row of instruments) {
    const entry = perMic.get(row.mic.trim());
    if (entry) entry.instruments += 1;
  }

  const freshness = [...perMic.values()].sort((a, b) => a.mic.localeCompare(b.mic));
  const cutoff = isoDaysAgo(STALE_DAYS);
  const behind = freshness.filter((f) => f.last_trade_date < cutoff);
  const failedJobs = [...latestPerJob.values()].filter((r) => r.status === "failed");
  const stale = quotes.filter((q) => q.is_stale).length;

  const degraded = behind.length > 0 || failedJobs.length > 0;

  return json(
    {
      status: degraded ? "degraded" : "ok",
      generated_at: new Date().toISOString(),
      instruments: instruments.length,
      stale_quotes: stale,
      markets_behind: behind.map((f) => f.mic),
      jobs: [...latestPerJob.values()].sort((a, b) => a.job.localeCompare(b.job)),
      freshness,
    },
    { ttl: TTL.health },
  );
}

function isoDaysAgo(days) {
  const d = new Date();
  d.setUTCDate(d.getUTCDate() - days);
  return d.toISOString().slice(0, 10);
}
