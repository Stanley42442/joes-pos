-- ============================================================
-- Migration 007: Weekly keep-alive cron job
-- ============================================================
-- Schedules a weekly pg_cron job that invokes the keep-alive
-- Edge Function, which pings Render + Vercel and touches the DB.
--
-- ── BEFORE running this migration ───────────────────────────
--
-- 1. Enable two extensions in Supabase Dashboard:
--      Database → Extensions → search "pg_cron"  → enable
--      Database → Extensions → search "pg_net"   → enable
--
-- 2. Deploy the edge function from the backend repo root:
--      supabase functions deploy keep-alive --project-ref <YOUR_PROJECT_REF>
--
-- 3. Set two secrets on the Edge Function
--    (Supabase Dashboard → Edge Functions → keep-alive → Secrets):
--      BACKEND_URL   = https://your-app.onrender.com
--      FRONTEND_URL  = https://your-dashboard.vercel.app
--
-- 4. Get your anon key:
--      Supabase Dashboard → Settings → API → anon / public key
--
-- 5. Replace the two placeholders below, then run in SQL Editor.
-- ============================================================

SELECT cron.schedule(
  'keep-alive-weekly',       -- job name (must be unique)
  '0 5 * * 1',               -- every Monday at 05:00 UTC (06:00 WAT)
  $$
  SELECT net.http_post(
    url     => 'https://<YOUR_PROJECT_REF>.supabase.co/functions/v1/keep-alive',
    headers => jsonb_build_object(
      'Authorization', 'Bearer <YOUR_SUPABASE_ANON_KEY>',
      'Content-Type',  'application/json'
    ),
    body    => '{}'::jsonb
  );
  $$
);

-- ── To verify the job was created ───────────────────────────
-- SELECT * FROM cron.job;

-- ── To remove the job if needed ─────────────────────────────
-- SELECT cron.unschedule('keep-alive-weekly');

-- ── To run it immediately for testing ───────────────────────
-- SELECT net.http_post(
--   url     => 'https://<YOUR_PROJECT_REF>.supabase.co/functions/v1/keep-alive',
--   headers => jsonb_build_object(
--     'Authorization', 'Bearer <YOUR_SUPABASE_ANON_KEY>',
--     'Content-Type',  'application/json'
--   ),
--   body    => '{}'::jsonb
-- );
