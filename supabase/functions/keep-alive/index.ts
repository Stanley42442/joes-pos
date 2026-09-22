/**
 * keep-alive Edge Function
 *
 * Runs weekly (via pg_cron — see migration 007) to prevent all three
 * services from going inactive:
 *
 *   1. Supabase   — the Edge Function invocation + DB query = project activity.
 *                   Prevents the project pausing after 7 days of no use.
 *   2. Render     — GET /health wakes the backend if it spun down.
 *                   (UptimeRobot already handles this, but belt-and-braces.)
 *   3. Vercel     — HEAD / warms the Next.js deployment.
 *                   (Vercel doesn't truly pause, but a hit keeps caches warm.)
 *
 * Required Edge Function secrets (set in Supabase Dashboard → Edge Functions):
 *   BACKEND_URL   — e.g. https://your-app.onrender.com
 *   FRONTEND_URL  — e.g. https://your-dashboard.vercel.app
 *
 * SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are injected automatically
 * by Supabase — you do NOT need to set them manually.
 */

import { createClient } from 'https://esm.sh/@supabase/supabase-js@2'

const BACKEND_URL  = Deno.env.get('BACKEND_URL')  ?? ''
const FRONTEND_URL = Deno.env.get('FRONTEND_URL') ?? ''

Deno.serve(async () => {
  const results: Record<string, string> = {
    timestamp: new Date().toISOString(),
    render:    'skipped — BACKEND_URL not set',
    vercel:    'skipped — FRONTEND_URL not set',
    supabase:  'pending',
  }

  // ── 1. Ping Render ─────────────────────────────────────────────
  if (BACKEND_URL) {
    try {
      const res = await fetch(`${BACKEND_URL}/health`, {
        method: 'GET',
        signal: AbortSignal.timeout(20_000),
      })
      results.render = res.ok ? 'ok' : `http_${res.status}`
    } catch (e: unknown) {
      results.render = `error: ${e instanceof Error ? e.message : String(e)}`
    }
  }

  // ── 2. Ping Vercel ─────────────────────────────────────────────
  if (FRONTEND_URL) {
    try {
      const res = await fetch(FRONTEND_URL, {
        method: 'HEAD',
        signal: AbortSignal.timeout(15_000),
      })
      results.vercel = res.ok ? 'ok' : `http_${res.status}`
    } catch (e: unknown) {
      results.vercel = `error: ${e instanceof Error ? e.message : String(e)}`
    }
  }

  // ── 3. Touch Supabase DB ───────────────────────────────────────
  // The Edge Function invocation itself counts as project activity,
  // but a real DB query is the belt-and-braces guarantee.
  try {
    const supabase = createClient(
      Deno.env.get('SUPABASE_URL')!,
      Deno.env.get('SUPABASE_SERVICE_ROLE_KEY')!,
    )
    const { error } = await supabase
      .from('app_settings')
      .select('key')
      .eq('key', 'pipeline_run_hour')
      .maybeSingle()

    results.supabase = error ? `error: ${error.message}` : 'ok'
  } catch (e: unknown) {
    results.supabase = `error: ${e instanceof Error ? e.message : String(e)}`
  }

  // ── 4. Return ─────────────────────────────────────────────────
  const allOk = Object.entries(results)
    .filter(([k]) => k !== 'timestamp')
    .every(([, v]) => v === 'ok' || v.startsWith('skipped'))

  console.log('[keep-alive]', JSON.stringify(results))

  return new Response(JSON.stringify(results, null, 2), {
    status:  allOk ? 200 : 207,
    headers: { 'Content-Type': 'application/json' },
  })
})
