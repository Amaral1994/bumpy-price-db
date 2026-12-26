-- 0013 — the alias layer: a ticker we do not hold, pointing at the instrument we do.
--
-- Storage stays listing-centric (rule 4). The same fund on London, Xetra, Amsterdam, SIX
-- and Milan is five instruments and we hold only some, so a holder searching CSPX gets a
-- 404 while SXR8.XETR is the same fund under the same ISIN. An alias is a pointer: no
-- prices, no R2 objects, nothing for EOD to refresh.
--
-- Decided 24 Dec 2026 over both the status quo and a fund-centric rewrite, on a measured
-- basis: serving one venue in place of another, same fund, differs by 0.07–0.20% at the
-- median from 2012 on, p95 under 0.75%.
--
-- Three things this migration gets right on purpose, each of them a lesson already paid
-- for in this project:
--
--   * RLS is enabled AND `select` is granted. A policy restricts which rows a role that
--     *already* has the privilege may see; it does not confer access. 0001 enabled RLS
--     without granting and every database-backed endpoint returned 42501 until 0002.
--   * The view is `security_invoker = true`. A view runs with its OWNER's rights
--     otherwise, so a postgres-owned view granted to anon reads straight past every policy
--     on the tables beneath it. Here that would leak instruments RLS hides — which is
--     exactly the `is_active` filter, so a withdrawn listing would become reachable
--     through its alias.
--   * No `is_active` column of its own. Reachability is the target's business, and
--     security_invoker makes the target's policy apply automatically. A second flag here
--     would be a second thing to forget.
--
-- An alias must never shadow a real (symbol, mic): the real listing has prices of its own
-- and the alias would hide them. That cannot be expressed as a constraint across two
-- tables, so it is enforced in two places that do not depend on each other —
-- `pricedb.universe.aliases.derive` refuses to emit such a row, and `check_db.py` asserts
-- the live table holds none.

begin;

create table instrument_aliases (
    -- The ticker as the other venue quotes it, e.g. 'CSPX' on XLON.
    symbol           text        not null,
    mic              char(4)     not null,

    -- The instrument actually served. ON DELETE CASCADE because correcting an identity
    -- means deleting the row (the (symbol, mic) unique constraint ignores is_active), and
    -- an alias pointing at a deleted instrument would 500 rather than 404.
    instrument_id    integer     not null references instruments (id) on delete cascade,

    -- Provenance, so a surprising alias can be traced back without re-deriving it.
    share_class_figi char(12)    not null,
    candidate_figi   char(12)    not null,
    source           text        not null default 'openfigi',
    added_at         timestamptz not null default now(),

    primary key (symbol, mic)
);

comment on table instrument_aliases is
    'Cross-listing tickers we do not hold, mapped to the instrument we do. Pointers only: '
    'no prices. Disclosure is not optional — the API must report x-aliased-from / '
    'aliased_from, because currency=native returns the TARGET''s currency and trading '
    'calendars differ by ~7 days a year.';

comment on column instrument_aliases.candidate_figi is
    'The composite FIGI of the listing we do NOT hold. Kept so an alias can be audited '
    'against OpenFIGI without re-running the whole derivation.';

create index instrument_aliases_instrument_idx on instrument_aliases (instrument_id);
-- A bare ticker is resolved without a MIC, so that lookup needs its own index: the
-- primary key is (symbol, mic) and leads on symbol, but PostgREST filters on symbol alone
-- and a prefix scan over a char(4) second column is not what we want to rely on.
create index instrument_aliases_symbol_idx on instrument_aliases (symbol);

alter table instrument_aliases enable row level security;

create policy anon_read on instrument_aliases
    for select to anon using (true);

grant select on instrument_aliases to anon;

-- ---------------------------------------------------------------------------
-- The resolution view. One query answers "what does this ticker point at", with the
-- target's own columns, so the edge needs no join and no second round trip.
--
-- security_invoker = true: without it this view would be the tunnel under instruments'
-- RLS described above. PG 15+, which Supabase is.
-- ---------------------------------------------------------------------------
create view alias_targets with (security_invoker = true) as
select
    a.symbol                as alias_symbol,
    a.mic                   as alias_mic,
    a.share_class_figi      as alias_share_class_figi,
    a.source                as alias_source,
    i.id,
    i.slug,
    i.symbol,
    i.yahoo_symbol,
    i.name,
    i.type,
    i.mic,
    i.currency,
    i.price_unit,
    i.country,
    i.timezone,
    i.first_date,
    i.last_date,
    -- Carried so /v1/instruments does not have to invent them for an alias row. A
    -- delisted target is still served (0011), and an alias of one must say so or the app
    -- renders a final close as a current price.
    i.is_active,
    i.is_delisted
from instrument_aliases a
join instruments i on i.id = a.instrument_id;

comment on view alias_targets is
    'instrument_aliases joined to its target. security_invoker = true, so instruments'' '
    'own RLS still applies and an alias cannot reach a listing the policy hides.';

grant select on alias_targets to anon;

commit;
