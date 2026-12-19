-- Let data_flags name what actually went wrong.
--
-- 0001's CHECK had no 'no_adj_close', so backfill.py filed unusable adjusted closes as
-- 'unit_suspect' to satisfy the constraint. Those are not remotely the same problem: one
-- is a price that may be 100x wrong in every converted variant, the other affects
-- total-return charts only and leaves raw prices usable. Conflating them hides the first
-- behind the second -- and the second is common (MB.MI alone has 2,487 such rows), so the
-- noise would bury the signal exactly when the universe widens to Europe.
--
-- 'price_scale_mix' is added for the deep LSE history that oscillates ~50x between
-- neighbouring days in runs rather than isolated spikes; it is currently recorded as
-- jump_gt_50pct, which understates it.

alter table data_flags drop constraint data_flags_kind_check;

alter table data_flags add constraint data_flags_kind_check check (kind in (
    'jump_gt_50pct',
    'negative_price',
    'zero_price',
    'zero_volume',
    'unit_suspect',
    'no_adj_close',
    'price_scale_mix',
    'stale_quote',
    'isin_conflict',
    'figi_unresolved'
));

-- Re-file the rows that were only ever labelled unit_suspect because nothing better
-- existed. The detail text is how they are told apart; a genuine unit correction reads
-- 'GBP/minor -> GBP/major'.
update data_flags
   set kind = 'no_adj_close'
 where kind = 'unit_suspect'
   and detail::text like '%adj_close unusable%';
