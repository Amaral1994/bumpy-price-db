-- market_freshness reported the freshest instrument per venue, not the stalest.
--
-- The view grouped on max(last_date), so a single current instrument made a whole venue
-- read as current. On 19 Dec 2026 XETR showed "18 Dec" on the strength of 13 instruments
-- out of 342, while 329 sat at 17 Dec, and /v1/health reported ~320 instruments behind
-- when the true figure was 773 of 1,646.
--
-- **This is the second time /v1/health has been blind in the one endpoint built to detect
-- staleness.** 0006 added this view to fix PostgREST's silent 1,000-row cap and shipped
-- this instead. An aggregate that can only ever improve the picture -- max over a column
-- where low is bad -- cannot report a problem, so the summary was structurally incapable
-- of saying what it existed to say.
--
-- The honest headline is the *stalest* instrument, so `last_trade_date` is gone rather
-- than redefined: a column whose name invites the max reading is how this happened. Three
-- explicit columns replace it, and `instruments_behind` makes a partial lag visible --
-- the Xetra ETF case, where a venue is neither current nor plainly broken.
--
-- Column names change, so this is a drop and create; `create or replace view` cannot
-- remove a column. Apply this *before* deploying the matching read API: PostgREST errors
-- on an unknown column in `select=`, so the old function 500s against the new view.

drop view if exists market_freshness;

create view market_freshness with (security_invoker = true) as
with per_mic as (
  select i.mic, max(i.last_date) as newest
    from instruments i
   where i.is_active
     and i.last_date is not null
   group by i.mic
)
select i.mic,
       count(*)::int                                       as instruments,
       -- The venue is only as fresh as its worst instrument.
       min(i.last_date)                                    as oldest_last_date,
       max(i.last_date)                                    as newest_last_date,
       -- Behind the rest of their own venue: a publication delay that hits some lines
       -- and not others, which neither min nor max alone would show.
       count(*) filter (where i.last_date < p.newest)::int  as instruments_behind,
       count(*) filter (where q.is_stale)::int              as stale_quotes
  from instruments i
  join per_mic p on p.mic = i.mic
  left join latest_quote q on q.instrument_id = i.id
 where i.is_active
   and i.last_date is not null
 group by i.mic;

-- security_invoker above keeps the anon_read policy on instruments in force; a
-- postgres-owned view without it reads straight past every policy beneath it.
grant select on market_freshness to anon;
