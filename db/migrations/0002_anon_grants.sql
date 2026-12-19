-- Grant the anon role the privilege its RLS policies filter.
--
-- 0001 enabled RLS and created `anon_read` policies, and stopped there. A policy does not
-- grant access: it restricts which rows a role that *already* has the table privilege may
-- see. Without GRANT SELECT the read API got, verbatim:
--
--   42501 permission denied for table job_runs
--   hint: Grant the required privileges to the current role with:
--         GRANT SELECT ON public.job_runs TO anon;
--
-- Supabase's default privileges did not cover these tables because the migration ran as
-- `postgres` through the session pooler. Granting explicitly means the schema no longer
-- depends on that, and applies unchanged to a bare local Postgres.
--
-- The two omissions are deliberate:
--   * data_flags       — internal review queue, not public (0001 gives it no policy either)
--   * schema_migrations — deployment metadata
-- Both keep RLS enabled with no policy, which denies every row regardless.

grant usage on schema public to anon;

grant select on
    sources,
    instruments,
    daily_prices,
    intraday_bars,
    latest_quote,
    fx_daily,
    fx_latest,
    corporate_actions,
    job_runs
to anon;

-- Writes stay with the service role used by GitHub Actions. Being explicit costs nothing
-- and makes a future GRANT ... ON ALL TABLES a visible mistake rather than a quiet one.
revoke insert, update, delete, truncate on all tables in schema public from anon;
