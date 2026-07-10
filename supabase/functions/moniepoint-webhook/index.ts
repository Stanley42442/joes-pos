/**
 * POS Dashboard — Moniepoint Webhook Receiver
 *
 * Receives real-time POS transaction events from Moniepoint,
 * verifies the HMAC-SHA256 signature, calculates profit inline
 * using the same logic as profit_calculator.py, and inserts a row.
 *
 * DEPLOY:
 *   supabase functions deploy moniepoint-webhook --no-verify-jwt
 *
 * REQUIRED SECRETS (Supabase Dashboard → Edge Functions → Secrets):
 *   MONIEPOINT_WEBHOOK_SECRET   — the secret shown after creating a subscription
 *   SUPABASE_URL                — auto-injected by Supabase
 *   SUPABASE_SERVICE_ROLE_KEY   — auto-injected by Supabase
 *
 * OPTIONAL SECRETS (for testing only — remove before production):
 *   WEBHOOK_DEV_MODE = "true"   — when set, a request with
 *                                  moniepoint-webhook-signature: skip
 *                                  bypasses HMAC verification.
 *
 * REGISTER IN MONIEPOINT APP:
 *   Developer → Webhooks → New Subscription
 *   URL: https://<your-project-ref>.supabase.co/functions/v1/moniepoint-webhook
 */

import { createClient } from "https://esm.sh/@supabase/supabase-js@2";

const WEBHOOK_SECRET       = Deno.env.get("MONIEPOINT_WEBHOOK_SECRET") ?? "";
const SUPABASE_URL         = Deno.env.get("SUPABASE_URL") ?? "";
const SUPABASE_SERVICE_KEY = Deno.env.get("SUPABASE_SERVICE_ROLE_KEY") ?? "";
const DEV_MODE             = Deno.env.get("WEBHOOK_DEV_MODE") === "true";

// ─────────────────────────────────────────────────────────────────────────────
// PROFIT CALCULATOR — ported from profit_calculator.py
// ─────────────────────────────────────────────────────────────────────────────

type ProviderSettings = Record<string, number>;

function round2(value: number): number {
  return Math.round((value + Number.EPSILON) * 100) / 100;
}

function getSetting(settings: ProviderSettings, key: string, fallback = 0): number {
  const val = settings[key];
  if (val === undefined || val === null) return fallback;
  const n = Number(val);
  return isNaN(n) ? fallback : n;
}

function calcWithdrawalCustomerCharge(
  amount: number,
  tierStep: number,
  chargePerTier: number
): number {
  if (tierStep <= 0) return 0;
  return Math.ceil(amount / tierStep) * chargePerTier;
}

function calcWithdrawalProviderFee(amount: number, rate: number, cap: number): number {
  let raw = amount * rate;
  if (cap > 0) raw = Math.min(raw, cap);
  return Math.max(0, raw);
}

interface ProfitResult {
  customer_charge:    number;
  provider_fee:       number;
  calculation_method: string;
}

function calculateProfit(
  amount: number,
  transactionType: string,
  settings: ProviderSettings
): ProfitResult {
  const t = transactionType.toUpperCase().trim();

  if (t === "WITHDRAWAL") {
    return {
      customer_charge: round2(
        calcWithdrawalCustomerCharge(
          amount,
          getSetting(settings, "withdrawal_tier_step",               5000),
          getSetting(settings, "withdrawal_customer_charge_per_tier", 100),
        )
      ),
      provider_fee: round2(
        calcWithdrawalProviderFee(
          amount,
          getSetting(settings, "withdrawal_provider_fee_percentage", 0.005),
          getSetting(settings, "withdrawal_provider_fee_flat",       0),
        )
      ),
      calculation_method: "tiered",
    };
  }

  if (t === "TRANSFER") {
    return {
      customer_charge:    round2(getSetting(settings, "transfer_customer_charge", 0)),
      provider_fee:       round2(getSetting(settings, "transfer_provider_fee",    0)),
      calculation_method: "flat",
    };
  }

  if (t === "DEPOSIT") {
    return {
      customer_charge:    round2(getSetting(settings, "deposit_customer_charge", 0)),
      provider_fee:       round2(getSetting(settings, "deposit_provider_fee",    0)),
      calculation_method: "flat",
    };
  }

  const vasMap: Record<string, string> = {
    AIRTIME:     "airtime_commission_percentage",
    DATA:        "data_commission_percentage",
    ELECTRICITY: "electricity_commission_percentage",
    TV:          "tv_commission_percentage",
    BETTING:     "betting_commission_percentage",
    BILLS:       "bills_commission_percentage",
  };

  if (vasMap[t]) {
    return {
      customer_charge:    round2(amount * getSetting(settings, vasMap[t], 0)),
      provider_fee:       0,
      calculation_method: "commission",
    };
  }

  if (t === "REVERSAL") {
    return { customer_charge: 0, provider_fee: 0, calculation_method: "reversal" };
  }

  return { customer_charge: 0, provider_fee: 0, calculation_method: "unknown" };
}

// ─────────────────────────────────────────────────────────────────────────────
// EVENT TYPE MAP
// ─────────────────────────────────────────────────────────────────────────────

const EVENT_TYPE_MAP: Record<string, string> = {
  V1_POS_WITHDRAWAL_TRANSACTION:    "WITHDRAWAL",
  V1_POS_PURCHASE_TRANSACTION:      "WITHDRAWAL",
  V1_POS_CARD_TRANSFER_TRANSACTION: "TRANSFER",
  V1_POS_TRANSFER_TRANSACTION:      "TRANSFER",
  V1_TRANSFER_TRANSACTION:          "TRANSFER",
  V1_POS_COLLECTION_TRANSACTION:    "DEPOSIT",
  V1_POS_PAY_CODE_TRANSACTION:      "DEPOSIT",
  V1_POS_BILL_PAYMENT_TRANSACTION:  "BILLS",
  V1_POS_AIRTIME_TRANSACTION:       "AIRTIME",
  V1_POS_BOOM_TRANSACTION:          "UNKNOWN",
};

function mapStatus(responseCode: string): string {
  return responseCode === "00" ? "SUCCESSFUL" : "FAILED";
}

// ─────────────────────────────────────────────────────────────────────────────
// SIGNATURE VERIFICATION
// Moniepoint: HMAC-SHA256( webhookId + "__" + timestamp + "__" + rawBody )
// then Base64-encodes the result.
// ─────────────────────────────────────────────────────────────────────────────

async function isSignatureValid(
  webhookId: string,
  timestamp: string,
  rawBody: string,
  signature: string,
  secret: string
): Promise<boolean> {
  if (!secret) {
    console.warn("MONIEPOINT_WEBHOOK_SECRET not set — skipping signature check");
    return true;
  }

  const encoder   = new TextEncoder();
  const data      = `${webhookId}__${timestamp}__${rawBody}`;
  const cryptoKey = await crypto.subtle.importKey(
    "raw",
    encoder.encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"]
  );

  const sigBuffer = await crypto.subtle.sign("HMAC", cryptoKey, encoder.encode(data));
  const computed  = btoa(String.fromCharCode(...new Uint8Array(sigBuffer)));
  return computed === signature;
}

// ─────────────────────────────────────────────────────────────────────────────
// MAIN HANDLER
// ─────────────────────────────────────────────────────────────────────────────

Deno.serve(async (req: Request) => {
  if (req.method !== "POST") {
    return new Response(JSON.stringify({ error: "Method not allowed" }), {
      status: 405,
      headers: { "Content-Type": "application/json" },
    });
  }

  const webhookId = req.headers.get("moniepoint-webhook-id") ?? "";
  const timestamp = req.headers.get("moniepoint-webhook-timestamp") ?? "";
  const signature = req.headers.get("moniepoint-webhook-signature") ?? "";

  const rawBody = await req.text();

  // ── Signature check — with optional dev bypass ─────────────────
  if (DEV_MODE && signature === "skip") {
    console.warn("⚠️  DEV_MODE: signature verification bypassed — do not use in production");
  } else {
    const valid = await isSignatureValid(webhookId, timestamp, rawBody, signature, WEBHOOK_SECRET);
    if (!valid) {
      console.error("Invalid webhook signature — rejecting");
      return new Response(JSON.stringify({ error: "Invalid signature" }), {
        status: 401,
        headers: { "Content-Type": "application/json" },
      });
    }
  }

  // ── Parse payload ─────────────────────────────────────────────
  let payload: Record<string, unknown>;
  try {
    payload = JSON.parse(rawBody);
  } catch {
    return new Response(JSON.stringify({ error: "Invalid JSON" }), {
      status: 400,
      headers: { "Content-Type": "application/json" },
    });
  }

  const eventId   = (payload.eventId  as string) ?? webhookId;
  const eventType = (payload.eventType as string) ?? "";
  const data      = ((payload.data ?? {}) as Record<string, unknown>);

  console.log(`Received: ${eventType} | eventId: ${eventId}`);

  const supabase = createClient(SUPABASE_URL, SUPABASE_SERVICE_KEY);

  // ── Idempotency — skip duplicates ─────────────────────────────
  const transactionReference = (data.transactionReference as string) ?? "";
  if (transactionReference) {
    const { data: existing } = await supabase
      .from("transactions")
      .select("id")
      .eq("transaction_reference", transactionReference)
      .eq("provider", "moniepoint")
      .maybeSingle();

    if (existing) {
      console.log(`Duplicate skipped: ${transactionReference}`);
      return new Response(JSON.stringify({ status: "duplicate", skipped: true }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
  }

  const responseCode    = (data.responseCode as string) ?? "";
  const status          = mapStatus(responseCode);
  const transactionType = EVENT_TYPE_MAP[eventType] ?? "UNKNOWN";
  const amountNaira     = ((data.amount as number) ?? 0) / 100;

  const transactionTime = (data.transactionTime as string) ?? "";
  const transactionDate = transactionTime
    ? transactionTime.split("T")[0]
    : new Date().toISOString().split("T")[0];

  const terminalSerial = (data.terminalSerial as string) ?? null;

  // ── Fetch provider_settings for profit calculation ─────────────
  let profitResult: ProfitResult = {
    customer_charge:    0,
    provider_fee:       0,
    calculation_method: "unknown",
  };

  if (status === "SUCCESSFUL" && transactionType !== "UNKNOWN") {
    const { data: settingsRow, error: settingsError } = await supabase
      .from("provider_settings")
      .select("*")
      .eq("provider_name", "moniepoint")
      .eq("is_active", true)
      .maybeSingle();

    if (settingsError || !settingsRow) {
      console.warn("Could not fetch moniepoint provider_settings — profit will be 0");
    } else {
      profitResult = calculateProfit(amountNaira, transactionType, settingsRow as ProviderSettings);
    }
  }

  // ── Insert ────────────────────────────────────────────────────
  const { error: insertError } = await supabase.from("transactions").insert({
    processed_email_id:    null,
    terminal_id:           terminalSerial,
    provider:              "moniepoint",
    transaction_type:      transactionType,
    amount:                amountNaira,
    status,
    transaction_date:      transactionDate,
    transaction_reference: transactionReference || null,
    webhook_event_id:      webhookId || null,
    customer_charge:       profitResult.customer_charge,
    provider_fee:          profitResult.provider_fee,
    calculation_method:    profitResult.calculation_method,
    raw_data: { eventId, eventType, webhookId, ...data },
  });

  if (insertError) {
    console.error("Insert failed:", insertError.message);
    return new Response(JSON.stringify({ error: insertError.message }), {
      status: 500,
      headers: { "Content-Type": "application/json" },
    });
  }

  console.log(
    `Saved: ${transactionReference} | ${transactionType} | ` +
    `₦${amountNaira} | charge: ₦${profitResult.customer_charge} | fee: ₦${profitResult.provider_fee}`
  );

  return new Response(
    JSON.stringify({
      status:          "ok",
      event:           eventType,
      amount:          amountNaira,
      customer_charge: profitResult.customer_charge,
      provider_fee:    profitResult.provider_fee,
    }),
    { status: 200, headers: { "Content-Type": "application/json" } }
  );
});
