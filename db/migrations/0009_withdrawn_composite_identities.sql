-- Let an instrument whose composite FIGI has been WITHDRAWN keep an identity.
--
-- Rule 4 keys on (compositeFIGI, MIC). That works for every listing that still trades,
-- and fails for one that does not: when a security is delisted, OpenFIGI stops
-- returning its composite entirely. Measured 26 Dec 2026 on Iridium Communications
-- (IRDM, Nasdaq) -- `No identifier found` for (IRDM, US) and for the bare ticker, and an
-- exhaustive /v3/search returns only two Milan lines (composite BBG01TNY4GR6) plus
-- Iridium debt. The Nasdaq composite is simply gone.
--
-- Keying such a row on the Milan composite would store Nasdaq USD prices under a Milan
-- identity, which is the IHG.L mistake made on purpose. So the slug keys on the
-- **share class** FIGI instead, which survives the delisting: bbg001t21jt7-xnas.
--
-- What this migration does NOT do is make the exception implicit. `identity_kind` is
-- generated, so it cannot drift from the data, and `check_db.py` asserts that a row
-- always has one FIGI or the other behind its immutable slug.

begin;

-- 1. A withdrawn composite is absent, not blank. The (composite_figi, mic) unique
--    constraint stays: Postgres treats nulls as distinct, so it still guards every row
--    that has a composite, and simply does not apply to the ones that do not.
alter table instruments alter column composite_figi drop not null;

-- The format check already tolerates null (`null ~ '...'` is null, not false), but say
-- so explicitly so a future reader does not have to work that out.
comment on column instruments.composite_figi is
    'Composite FIGI (rule 4). Null only when the issuer has been delisted and OpenFIGI '
    'has withdrawn it; such a row keys its slug on share_class_figi instead.';

-- 2. Every row must carry something immutable behind its slug, which is an R2 object
--    path. Neither FIGI means nothing to key on.
alter table instruments add constraint instruments_has_an_identity
    check (composite_figi is not null or share_class_figi is not null);

-- 3. Make the exception visible and queryable rather than inferred at each call site.
--    Generated, so it cannot be set wrong or go stale.
alter table instruments add column identity_kind text
    generated always as (
        case when composite_figi is null then 'share_class' else 'composite' end
    ) stored;

comment on column instruments.identity_kind is
    'Which FIGI the slug is keyed on. share_class means the composite was withdrawn.';

-- 4. The import source. `redistribution_ok` is false: a hand-exported file is only ever
--    as redistributable as wherever it came from, and recording that is the whole point
--    of keeping licensing posture in data (rule 5).
insert into sources (code, name, kind, redistribution_ok, notes) values
    ('manual_csv', 'Manual CSV import', 'price', false,
     'One-off import of a series no reachable API serves, e.g. a delisted listing. '
     'Written through sources.CsvSource like any other adapter (rule 3). Not refreshed '
     'by EOD or intraday: an imported instrument is dead.')
on conflict (code) do nothing;

commit;
