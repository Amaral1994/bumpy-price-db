-- Mark the imported Iridium listing inactive. It is delisted; that is what the flag means.
--
-- Without this, /v1/health reads `degraded` forever. `market_freshness` compares every
-- active instrument's last_date against its venue's newest, and IRDM's stops at
-- 2026-12-16 by definition -- so XNAS showed `instruments_behind: 1` within minutes of
-- the import, and no future run could ever clear it. A monitor that is permanently
-- degraded for a known-good reason is a monitor nobody reads, which is the opposite of
-- what 0006 and 0007 were for.
--
-- Nothing is hidden by this. No API endpoint filters on is_active: /v1/instruments still
-- returns the row and now reports `is_active: false`, which is the signal an app needs to
-- render "delisted" rather than showing a 10-day-old price as current. /v1/history reads
-- R2 and is unaffected. `actions.py` already skips inactive rows, which is correct --
-- there will never be another Iridium dividend.
--
-- The instruments upsert does not carry is_active, so a later `loaddb` preserves this
-- rather than resetting it.

begin;

update instruments
   set is_active = false,
       updated_at = now()
 where slug = 'bbg001t21jt7-xnas'
   and is_active;

commit;
