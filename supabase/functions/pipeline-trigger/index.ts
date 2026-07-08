/**
 * POS Dashboard — Pipeline Trigger Edge Function
 *
 * Runs every hour via Supabase cron.
 * Checks `app_settings.pipeline_run_hour` and only triggers
 * the Render-hosted Python pipeline when the current UTC hour matches.
 *
 * DEPLOY:
 *   supabase functions deploy pipeline-trigger --no-verify-jwt
 *
 * SCHEDULE (Supabase Dashboard → Edge Functions → pipeline-trigger):
 *   Cron expression:  0 * * * *   (top of every hour, UTC)
 *
 * REQUIRED SECRETS (Supabase Dashboard → Edge Functions → Secrets):
 *   PIPELINE_SERVICE_URL      https://your-app.onrender.com
 *   PIPELINE_WEBHOOK_SECRET   (same value as in your .envrc)
 *   SUPABASE_URL              (auto-injected by Supabase)
 *   SUPABASE_SERVICE_ROLE_KEY (auto-injected by Supabase)
 */

import { createClient } from "https://esm.sh/@supabase/supabase-js@2";

const PIPELINE_SERVICE_URL    = Deno.env.get("PIPELINE_SERVICE_URL") ?? "";
const PIPELINE_WEBHOOK_SECRET = Deno.env.get("PIPELINE_WEBHOOK_SECRET") ?? "";
const SUPABASE_URL            = Deno.env.get("SUPABASE_URL") ?? "";
const SUPABASE_SERVICE_KEY    = Deno.env.get("SUPABASE_SERVICE_ROLE_KEY") ?? "";

// ── HMAC-SHA256 signature ──────────────────────────────────────
async function signPayload(payload: string, secret: string): Promise<string> {
  const encoder  = new TextEncoder();
  const keyData  = encoder.encode(secret);
  const msgData  = encoder.encode(payload);

  const cryptoKey = await crypto.subtle.importKey(
    "raw",
    keyData,
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"]
  );

  const sigBuffer = await crypto.subtle.sign("HMAC", cryptoKey, msgData);
  const hex = Array.from(new Uint8Array(sigBuffer))
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");

  return `sha256=${hex}`;
}

// ── Log run to Supabase ────────────────────────────────────────
async function logRun(
  status: "success" | "failed" | "timeout" | "skipped",
  httpStatus: number | null,
  result: unknown
): Promise<void> {
  if (!SUPABASE_URL || !SUPABASE_SERVICE_KEY) return;
  const supabase = createClient(SUPABASE_URL, SUPABASE_SERVICE_KEY);
  const { error } = await supabase.from("pipeline_runs").insert({
    triggered_at: new Date().toISOString(),
    status,
    http_status: httpStatus,
    result,
  });
  if (error) console.error("Failed to log pipeline run:", error.message);
}

// ── Read preferred run hour from app_settings ──────────────────
async function getPreferredRunHour(): Promise<number> {
  if (!SUPABASE_URL || !SUPABASE_SERVICE_KEY) return 22; // default fallback

  const supabase = createClient(SUPABASE_URL, SUPABASE_SERVICE_KEY);
  const { data, error } = await supabase
    .from("app_settings")
    .select("value")
    .eq("key", "pipeline_run_hour")
    .single();

  if (error || !data) {
    console.warn("Could not read pipeline_run_hour from app_settings, using default 22.");
    return 22;
  }

  const hour = parseInt(data.value, 10);
  return isNaN(hour) ? 22 : Math.max(0, Math.min(23, hour));
}

// ── Main handler ───────────────────────────────────────────────
Deno.serve(async (_req: Request) => {
  const now            = new Date();
  const currentHour    = now.getUTCHours();
  const triggeredAt    = now.toISOString();
  const preferredHour  = await getPreferredRunHour();

  console.log(`Current UTC hour: ${currentHour}, preferred run hour: ${preferredHour}`);

  // ── Hour check — skip if it's not time yet ───────────────────
  if (currentHour !== preferredHour) {
    const msg = `Skipping — not the scheduled hour (${currentHour} ≠ ${preferredHour} UTC)`;
    console.log(msg);
    // Don't log skips to pipeline_runs — would create 23 noise rows per day
    return new Response(JSON.stringify({ status: "skipped", message: msg }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  }

  // ── Config guard ─────────────────────────────────────────────
  if (!PIPELINE_SERVICE_URL) {
    const msg = "PIPELINE_SERVICE_URL secret is not set on this Edge Function.";
    console.error(msg);
    await logRun("failed", null, { error: msg });
    return new Response(JSON.stringify({ error: msg }), {
      status: 500,
      headers: { "Content-Type": "application/json" },
    });
  }

  // ── Build signed payload ──────────────────────────────────────
  const payload = JSON.stringify({
    triggered_at: triggeredAt,
    source: "supabase-edge-function-cron",
  });

  const signature = PIPELINE_WEBHOOK_SECRET
    ? await signPayload(payload, PIPELINE_WEBHOOK_SECRET)
    : "";

  // ── Call the Python pipeline on Render ───────────────────────
  const targetUrl = `${PIPELINE_SERVICE_URL.replace(/\/$/, "")}/run`;
  console.log(`Hour matched — triggering pipeline at ${targetUrl}`);

  let httpStatus: number | null = null;
  let result: unknown;

  try {
    const controller = new AbortController();
    const timeout    = setTimeout(() => controller.abort(), 25_000);

    const response = await fetch(targetUrl, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        ...(signature ? { "X-Webhook-Signature": signature } : {}),
      },
      body: payload,
      signal: controller.signal,
    });

    clearTimeout(timeout);
    httpStatus = response.status;
    result     = await response.json();

    console.log(`Pipeline responded ${httpStatus}:`, JSON.stringify(result));

    await logRun(response.ok ? "success" : "failed", httpStatus, result);

    return new Response(JSON.stringify(result), {
      status: httpStatus,
      headers: { "Content-Type": "application/json" },
    });

  } catch (err) {
    const isTimeout = err instanceof Error && err.name === "AbortError";
    const errorMsg  = isTimeout ? "Request timed out after 25s" : String(err);

    console.error("Pipeline trigger error:", errorMsg);
    await logRun(isTimeout ? "timeout" : "failed", httpStatus, { error: errorMsg });

    return new Response(JSON.stringify({ error: errorMsg }), {
      status: 504,
      headers: { "Content-Type": "application/json" },
    });
  }
});
