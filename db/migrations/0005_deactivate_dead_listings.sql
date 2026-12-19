-- Retire two instruments that can never carry prices.
--
-- Both were loaded into `instruments` before they were removed from the universe, so they
-- sit in the catalogue with last_date null and no quotes, and `/v1/instruments` lists them
-- as tradeable. loaddb upserts and never deletes, so nothing else would clear them.
--
--   bbg00424ssq0-xbru  Delta Lloyd -- acquired 2017; OpenFIGI no longer resolves the FIGI
--   bbg00dghm1g2-xbru  Ahold Delhaize's Euronext Brussels line. The FIGI and venue are
--                      correct; Yahoo simply has no Brussels feed, and the Amsterdam line
--                      is already seeded as bbg000bbbbr6-xams. Deliberately NOT repointed
--                      at AD.AS: that would store Amsterdam prices under a Brussels slug.
--
-- Deactivated rather than deleted. The anon_read policy on instruments is
-- `using (is_active)`, so these drop out of the public API immediately, while the rows
-- stay for provenance and their slugs stay permanently claimed (rule 4).

update instruments
   set is_active = false
 where slug in ('bbg00424ssq0-xbru', 'bbg00dghm1g2-xbru');
