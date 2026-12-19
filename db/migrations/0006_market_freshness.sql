-- Aggregate freshness in the database, because PostgREST caps rows at 1,000.
--
-- /v1/health asked for `limit=5000` and silently received 1,000, so once the universe
-- passed that it reported "instruments: 1000" and, worse, computed per-market freshness
-- from a truncated sample -- 646 instruments, and any stale venue among them, were
-- invisible to the very endpoint meant to detect staleness. Raising the limit cannot fix
-- it; the cap is server-side.
--
-- PostgREST has no GROUP BY, so the grouping has to exist as a relation. Fifteen rows
-- instead of 1,648 also suits the 10 ms edge budget far better than paging ever would.
--
-- security_invoker (PG 15+) makes the view run with the caller's privileges, so the
-- anon_read policy on instruments -- `using (is_active)` -- still applies. Without it a
-- view owned by postgres would bypass RLS and expose inactive rows.

create view market_freshness with (security_invoker = true) as
select i.mic,
       count(*)::int                                   as instruments,
       max(i.last_date)                                as last_trade_date,
       count(*) filter (where q.is_stale)::int         as stale_quotes
  from instruments i
  left join latest_quote q on q.instrument_id = i.id
 where i.is_active
   and i.last_date is not null
 group by i.mic;

grant select on market_freshness to anon;
