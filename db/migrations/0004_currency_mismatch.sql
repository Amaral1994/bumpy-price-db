-- Separate "the unit convention differed" from "this may be the wrong listing".
--
-- The backfill trusts the source's own currency string over the seeded venue default,
-- which is right: it is what stops GBp being read as GBP. But it filed two very different
-- situations under one flag.
--
-- A *unit* disagreement (GBP/minor -> GBP/major) is a convention difference on the same
-- security, and accepting the source is correct.
--
-- A *currency* disagreement is a different claim entirely. Measured 19 Dec 2026: Yahoo
-- returns USD major-unit prices for IHG.L and CPG.L, and the series is identical to the
-- NYSE ADR (IHG.L/IHG ratio 0.9973 over 20 sessions). So the prices are internally
-- consistent and not 100x wrong -- but they are the ADR's prices stored under an XLON
-- identity. The instrument says London; the data says New York.
--
-- Per rule 6 these are flagged and kept rather than dropped, consistent with how >50%
-- moves are handled. But they need their own kind so they can be found.

alter table data_flags drop constraint data_flags_kind_check;

alter table data_flags add constraint data_flags_kind_check check (kind in (
    'jump_gt_50pct',
    'negative_price',
    'zero_price',
    'zero_volume',
    'unit_suspect',
    'currency_mismatch',
    'no_adj_close',
    'price_scale_mix',
    'stale_quote',
    'isin_conflict',
    'figi_unresolved'
));
