-- Separate "no longer trades" from "not served". 0010 conflated them and hid IRDM.
--
-- `is_active` is not a label: `anon_read on instruments` is `using (is_active)`, so
-- clearing it removes the row from the public API altogether. That is right for the
-- 0005 rows, which are dead listings with no history at all. It is wrong for a delisted
-- instrument we have deliberately imported seven years of prices for -- within minutes
-- of 0010, `/v1/instruments?search=Iridium` returned nothing and `/v1/history/IRDM`
-- 404'd, which is the exact opposite of why the series was imported.
--
-- So 0010 is reverted and the real problem gets its own flag. The problem was never
-- visibility: it was that `market_freshness` judges every active instrument against its
-- venue's newest date, and a delisted series can never catch up, so `/v1/health` read
-- `degraded` for ever with `instruments_behind: 1`.
--
-- `is_delisted` is also the signal the app actually wants. A portfolio tracker has to
-- show a holding that stopped trading differently from one that is live -- otherwise it
-- renders a ten-day-old close as today's price -- and `last_date` alone cannot say
-- whether a series has ended or merely lagged.

begin;

alter table instruments
    add column if not exists is_delisted boolean not null default false;

comment on column instruments.is_delisted is
    'The listing has stopped trading: its series is complete and will never advance. '
    'Still served -- unlike is_active, which the anon RLS policy uses to hide a row.';

update instruments
   set is_delisted = true,
       is_active   = true,          -- undo 0010: it made the row unreadable by anon
       updated_at  = now()
 where slug = 'bbg001t21jt7-xnas';

-- Freshness is a question about instruments something refreshes. Asking it of a
-- finished series produces an alert that can never be cleared, and a monitor that is
-- permanently red is one nobody reads -- the third time /v1/health has been wrong in
-- the endpoint built to detect staleness (see 0006 and 0007).
drop view if exists market_freshness;

create view market_freshness with (security_invoker = true) as
with per_mic as (
  select i.mic, max(i.last_date) as newest
    from instruments i
   where i.is_active
     and not i.is_delisted
     and i.last_date is not null
   group by i.mic
)
select i.mic,
       count(*)::int                                       as instruments,
       min(i.last_date)                                    as oldest_last_date,
       max(i.last_date)                                    as newest_last_date,
       count(*) filter (where i.last_date < p.newest)::int  as instruments_behind,
       count(*) filter (where q.is_stale)::int              as stale_quotes
  from instruments i
  join per_mic p on p.mic = i.mic
  left join latest_quote q on q.instrument_id = i.id
 where i.is_active
   and not i.is_delisted
   and i.last_date is not null
 group by i.mic;

grant select on market_freshness to anon;

commit;
