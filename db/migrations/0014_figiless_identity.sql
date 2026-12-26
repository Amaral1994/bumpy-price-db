-- Let a listing with NO FIGI of either kind keep an identity.
--
-- 0009 widened rule 4 once, on the belief stated in its own comment that "the share class
-- survives a delisting". Measured on Astra Space (ASTR, Nasdaq) on 26 Dec 2026, it does
-- not always: `TICKER ASTR` with exchCode US, micCode XNAS and micCode XNGS all answer
-- *No identifier found*, and an exhaustive /v3/search returns 100 rows for "Astra Space"
-- -- every one an Equity Option -- plus two EURO MTN debt lines, and **not one of them
-- carries a shareClassFIGI**. `"Holicity"`, the SPAC predecessor, returns 0 rows. So
-- 0009's escape hatch cannot reach it, and `instruments_has_an_identity` refuses the row.
--
-- This is a product decision, not a fix: keying on `(ticker, MIC)` is genuinely weaker
-- than either FIGI, because a ticker is reassigned by exchanges and a FIGI is not. Taken
-- deliberately on 26 Dec 2026 so a delisted holding can be served at all.
--
-- What keeps it honest:
--   * `identity_kind` gains a third value, so the weak case is queryable rather than
--     inferred -- the same reason 0009 made it generated.
--   * `(symbol, mic)` is already unique, which is exactly what such a slug keys on, so
--     the identity is at least as unique as the slug it produces.
--   * The slug is still immutable. `astr-xnas` is an R2 object path like any other.
--
-- A row may only take this route when BOTH FIGIs are genuinely absent -- stated in
-- `sources.EXTRA_LISTINGS` as `slug_key`, never inferred, because once anything is
-- written under the slug it cannot change.

begin;

-- 1. Drop the generated column before relaxing the constraint it describes: Postgres
--    cannot alter a generation expression in place, and leaving it would report
--    'composite' for a row that has neither FIGI.
alter table instruments drop column identity_kind;

alter table instruments drop constraint instruments_has_an_identity;

-- 2. No constraint replaces it. The invariant that mattered -- something immutable
--    behind every slug -- is now carried by `(symbol, mic)` being unique for the
--    FIGI-less case, and asserted per-kind by check_db.py, which can say *why* a row
--    has no FIGI where a CHECK can only say that it does not.
alter table instruments add column identity_kind text
    generated always as (
        case
            when composite_figi is not null then 'composite'
            when share_class_figi is not null then 'share_class'
            else 'ticker_venue'
        end
    ) stored;

comment on column instruments.identity_kind is
    'Which identity the slug is keyed on. composite = rule 4. share_class = the composite '
    'was withdrawn (0009). ticker_venue = neither FIGI exists (0014); weaker than rule 4 '
    'wants, since a ticker can be reassigned -- see docs and CLAUDE.md before adding one.';

commit;
