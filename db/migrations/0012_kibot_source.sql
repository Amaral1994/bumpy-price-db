-- 0012 — register Kibot as a price source, with its licensing posture in data.
--
-- No price row references this source yet, and that is the point of adding it now.
-- Kibot is the first source checked that keeps delisted history and serves a genuine
-- unadjusted series, so it will be reached for again; and it is the one source where
-- forgetting the posture is a breach of a contract rather than a terms-of-service risk.
-- `sources.redistribution_ok` exists so the posture is "impossible to forget" (0001), and
-- a row that is there before the first price row is the only version of that which works.
--
-- The posture, researched 26 Dec 2026 and recorded in CLAUDE.md and docs/KIBOT_DESIGN.md
-- so it is not re-derived:
--
--   * "the price data itself may not be sent to visitors or app users", with tables,
--     series and downloadable price lists excluded. That is /v1/history described.
--   * Paying does not lift it. The bulk-pull clause and the redistribution clause are
--     separate; only the first is about volume.
--   * Data already downloaded is yours to keep permanently, with no delete-on-termination
--     clause — better retention than Tiingo, Intrinio or Sharadar.
--   * Licence scope is two computers, which ephemeral CI runners are not. Kibot is
--     therefore not wired into any scheduled workflow.
--
-- Current use is pricedb.archive only: a private bucket with no Pages binding, keyed by
-- symbol rather than slug, because ASTR and CBSX have no FIGI of either kind to key on.

begin;

insert into sources (code, name, kind, redistribution_ok, notes) values
    ('kibot', 'Kibot', 'price', false,
     'Fallback for series no other source keeps: retains delisted history and serves a '
     'real unadjusted variant. REDISTRIBUTION FORBIDDEN at every tier, paid included — '
     'must never reach /v1/history. US stocks and ETFs only; daily only on guest. '
     'Licence scope is two computers, so pulls run locally, never in CI. '
     'See docs/KIBOT_DESIGN.md.')
on conflict (code) do nothing;

commit;
