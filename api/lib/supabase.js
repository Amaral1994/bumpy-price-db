// Postgres access from the edge, through Supabase's PostgREST endpoint.
//
// The anon key is used, never service_role: RLS limits anon to SELECT, and a key that
// ships in a public Pages Function must not be able to write. Rule 9 still applies --
// /v1/history never comes through here, because Supabase's 5 GB egress is the binding
// limit, not its 500 MB of storage.

import { ApiError } from "./http.js";

export function restUrl(env, path, params = {}) {
  const url = new URL(`${env.SUPABASE_URL}/rest/v1/${path}`);
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null) url.searchParams.set(key, value);
  }
  return url;
}

export async function select(env, path, params = {}, { headers = {} } = {}) {
  if (!env.SUPABASE_URL || !env.SUPABASE_ANON_KEY) {
    throw new ApiError(503, "not_configured", "The API is not configured for database access.");
  }

  const response = await fetch(restUrl(env, path, params), {
    headers: {
      apikey: env.SUPABASE_ANON_KEY,
      authorization: `Bearer ${env.SUPABASE_ANON_KEY}`,
      accept: "application/json",
      ...headers,
    },
    // Supabase responses are small and change on a known cadence; letting Cloudflare
    // hold them briefly keeps repeated origin reads off the 5 GB egress budget.
    cf: { cacheTtl: 20, cacheEverything: true },
  });

  if (!response.ok) {
    const detail = await response.text();
    throw new ApiError(
      503,
      "upstream_unavailable",
      `Database read failed (${response.status}): ${detail.slice(0, 200)}`,
    );
  }
  return response.json();
}

/** PostgREST `in` filter: in.("A","B"). Quoting matters for symbols containing a dot. */
// PostgREST refuses to return more than this many rows per request, whatever `limit`
// says (Supabase sets db-max-rows). Asking for 5000 and getting 1000 is silent, so any
// query that can exceed it must page or say it truncated.
export const MAX_ROWS = 1000;

export function inList(values) {
  return `in.(${values.map((v) => `"${String(v).replace(/"/g, '')}"`).join(",")})`;
}
