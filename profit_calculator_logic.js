/**
 * profit_calculator_logic.js
 *
 * Calculates the profit for every POS transaction type based on settings
 * the merchant configures themselves in the dashboard.
 *
 * Settings are fetched from the `provider_settings` Supabase table and
 * passed in per-provider. No rates are hardcoded here — the user owns them.
 *
 * ─────────────────────────────────────────────────────────────────────────
 * Expected `settings` object shape (from provider_settings table):
 * ─────────────────────────────────────────────────────────────────────────
 * {
 *   provider_name: string,                // e.g. "Moniepoint"
 *
 *   // ── Withdrawals (tiered) ──────────────────────────────────────────
 *   withdrawal_tier_step:       number,   // Interval size e.g. 5000 (₦5,000)
 *   withdrawal_tier_amount:     number,   // Charge per tier e.g. 100 (₦100)
 *   provider_withdrawal_rate:   number,   // Provider % e.g. 0.005 (0.5%)
 *   provider_withdrawal_cap:    number,   // Max provider fee e.g. 100 (₦100)
 *   provider_withdrawal_min:    number,   // Min provider fee e.g. 10 (₦10)
 *
 *   // ── Transfers (flat) ──────────────────────────────────────────────
 *   transfer_customer_charge:   number,   // Flat charge to customer e.g. 100
 *   transfer_provider_fee:      number,   // Flat cost from provider e.g. 20
 *
 *   // ── Deposits (flat) ───────────────────────────────────────────────
 *   deposit_customer_charge:    number,   // Flat charge to customer e.g. 50
 *   deposit_provider_fee:       number,   // Flat cost from provider e.g. 10
 *
 *   // ── Airtime & Data (commission from provider) ─────────────────────
 *   airtime_commission_rate:    number,   // e.g. 0.02 (2%)
 *   data_commission_rate:       number,   // e.g. 0.02 (2%)
 *
 *   // ── Bills (commission from provider) ─────────────────────────────
 *   electricity_commission_rate: number,  // e.g. 0.01 (1%)
 *   tv_commission_rate:          number,  // e.g. 0.01 (1%)
 *   betting_commission_rate:     number,  // e.g. 0.005 (0.5%)
 *   bills_commission_rate:       number,  // Generic fallback e.g. 0.01
 *   bills_provider_fee:          number,  // Provider cost for bills e.g. 0
 * }
 */

"use strict";

// ──────────────────────────────────────────────────────────────────────────
// Internal helpers
// ──────────────────────────────────────────────────────────────────────────

/**
 * Calculates the tiered customer charge for cash withdrawals.
 *
 * The rule: every ₦[step] withdrawn incurs ₦[tierAmount] charge.
 * ₦4,999 → tier 1 → ₦100
 * ₦5,000 → tier 1 → ₦100   (Math.ceil(5000/5000) = 1)
 * ₦5,001 → tier 2 → ₦200   (Math.ceil(5001/5000) = 2)
 *
 * @param {number} amount        - Transaction amount in naira
 * @param {number} tierStep      - Tier interval (e.g. 5000)
 * @param {number} tierAmount    - Charge per tier (e.g. 100)
 * @returns {number}
 */
function calcWithdrawalCustomerCharge(amount, tierStep, tierAmount) {
  const tiers = Math.ceil(amount / tierStep);
  return tiers * tierAmount;
}

/**
 * Calculates the provider's fee for a withdrawal.
 * Percentage-based with a minimum floor and a maximum cap.
 *
 * @param {number} amount   - Transaction amount
 * @param {number} rate     - Provider percentage e.g. 0.005
 * @param {number} cap      - Maximum fee in naira e.g. 100
 * @param {number} minimum  - Minimum fee in naira e.g. 10
 * @returns {number}
 */
function calcWithdrawalProviderFee(amount, rate, cap, minimum = 0) {
  const raw = amount * rate;
  return Math.max(minimum, Math.min(raw, cap));
}

/**
 * Round a naira value to 2 decimal places.
 * @param {number} val
 * @returns {number}
 */
function round(val) {
  return Math.round(val * 100) / 100;
}

// ──────────────────────────────────────────────────────────────────────────
// Core profit calculation
// ──────────────────────────────────────────────────────────────────────────

/**
 * Calculate the profit breakdown for a single transaction.
 *
 * Returns a full breakdown object rather than a bare number so the dashboard
 * can display itemised revenue and cost columns, not just the net profit.
 *
 * @param {number} amount    - Transaction amount (naira)
 * @param {string} type      - Transaction type (see ALLOWED CATEGORIES in prompt)
 * @param {object} settings  - Provider settings from the DB (see header above)
 * @returns {{
 *   type: string,
 *   amount: number,
 *   customerCharge: number,
 *   providerFee: number,
 *   profit: number,
 *   calculationMethod: string,
 *   error?: string
 * }}
 */
function calculateTransactionProfit(amount, type, settings) {
  let customerCharge = 0;
  let providerFee    = 0;
  let method         = "";

  switch (type) {

    // ── Cash Withdrawals ─────────────────────────────────────────────────
    case "WITHDRAWAL": {
      customerCharge = calcWithdrawalCustomerCharge(
        amount,
        settings.withdrawal_tier_step,
        settings.withdrawal_tier_amount
      );
      providerFee = calcWithdrawalProviderFee(
        amount,
        settings.provider_withdrawal_rate,
        settings.provider_withdrawal_cap,
        settings.provider_withdrawal_min ?? 0
      );
      method = "tiered";
      break;
    }

    // ── Transfers (customer sends money) ─────────────────────────────────
    case "TRANSFER": {
      customerCharge = settings.transfer_customer_charge ?? 0;
      providerFee    = settings.transfer_provider_fee    ?? 0;
      method         = "flat";
      break;
    }

    // ── Deposits (customer brings cash) ──────────────────────────────────
    case "DEPOSIT": {
      customerCharge = settings.deposit_customer_charge ?? 0;
      providerFee    = settings.deposit_provider_fee    ?? 0;
      method         = "flat";
      break;
    }

    // ── Airtime ───────────────────────────────────────────────────────────
    // The provider gives the merchant a commission — no direct customer charge.
    case "AIRTIME": {
      customerCharge = amount * (settings.airtime_commission_rate ?? 0);
      providerFee    = 0;
      method         = "commission";
      break;
    }

    // ── Data Bundles ──────────────────────────────────────────────────────
    case "DATA": {
      customerCharge = amount * (settings.data_commission_rate ?? 0);
      providerFee    = 0;
      method         = "commission";
      break;
    }

    // ── Electricity / NEPA / PHCN ─────────────────────────────────────────
    case "ELECTRICITY":
    case "NEPA": {
      customerCharge = amount * (settings.electricity_commission_rate ?? 0);
      providerFee    = settings.bills_provider_fee ?? 0;
      method         = "commission";
      break;
    }

    // ── Cable TV ──────────────────────────────────────────────────────────
    case "TV":
    case "DSTV":
    case "GOTV":
    case "STARTIMES": {
      customerCharge = amount * (settings.tv_commission_rate ?? 0);
      providerFee    = settings.bills_provider_fee ?? 0;
      method         = "commission";
      break;
    }

    // ── Betting / Sports Wagering ─────────────────────────────────────────
    case "BETTING": {
      customerCharge = amount * (settings.betting_commission_rate ?? 0);
      providerFee    = settings.bills_provider_fee ?? 0;
      method         = "commission";
      break;
    }

    // ── Generic Bills (water, internet, etc.) ─────────────────────────────
    case "BILLS": {
      customerCharge = amount * (settings.bills_commission_rate ?? 0.01);
      providerFee    = settings.bills_provider_fee ?? 0;
      method         = "commission_generic";
      break;
    }

    // ── Unknown type ──────────────────────────────────────────────────────
    default: {
      console.warn(`[POS Calculator] Unknown transaction type: "${type}". Profit set to 0.`);
      return {
        type,
        amount:         round(amount),
        customerCharge: 0,
        providerFee:    0,
        profit:         0,
        calculationMethod: "unknown",
        error: `Unrecognised transaction type: "${type}"`,
      };
    }
  }

  return {
    type,
    amount:            round(amount),
    customerCharge:    round(customerCharge),
    providerFee:       round(providerFee),
    profit:            round(customerCharge - providerFee),
    calculationMethod: method,
  };
}


// ──────────────────────────────────────────────────────────────────────────
// Daily summary — per-terminal totals + cumulative across all terminals
// ──────────────────────────────────────────────────────────────────────────

/**
 * Process an entire day's parsed transaction array and produce:
 *   - per-terminal breakdowns
 *   - a cumulative total across all terminals
 *
 * @param {Array<{
 *   type: string,
 *   amount: number,
 *   status: string,
 *   provider_name: string,
 *   terminal_id?: string
 * }>} transactions - AI-extracted transactions from the email pipeline
 *
 * @param {Object.<string, object>} settingsByProvider
 *   Map of provider_name → settings object, e.g.:
 *   { "Moniepoint": { withdrawal_tier_step: 5000, ... }, "OPay": { ... } }
 *
 * @returns {{
 *   terminalSummaries: Object,
 *   cumulativeSummary: Object
 * }}
 */
function calculateDailySummary(transactions, settingsByProvider) {
  const terminalSummaries = {};

  const cumulativeSummary = {
    totalRevenue:     0,
    totalProviderFees: 0,
    totalProfit:      0,
    transactionCount: 0,
    byType:           {},
  };

  for (const tx of transactions) {
    // Only count successful transactions in profit calculations
    if (tx.status !== "SUCCESS") continue;

    const settings = settingsByProvider[tx.provider_name];
    if (!settings) {
      console.warn(
        `[POS Calculator] No settings for provider "${tx.provider_name}". ` +
        `Configure it in the dashboard. Skipping transaction.`
      );
      continue;
    }

    const result = calculateTransactionProfit(tx.amount, tx.type, settings);

    // ── Per-terminal accumulation ──────────────────────────────────────
    const terminalKey = tx.terminal_id || tx.provider_name;

    if (!terminalSummaries[terminalKey]) {
      terminalSummaries[terminalKey] = {
        provider:          tx.provider_name,
        terminalId:        tx.terminal_id ?? null,
        totalRevenue:      0,
        totalProviderFees: 0,
        totalProfit:       0,
        transactionCount:  0,
        byType:            {},
      };
    }

    const term = terminalSummaries[terminalKey];
    term.totalRevenue      += result.customerCharge;
    term.totalProviderFees += result.providerFee;
    term.totalProfit       += result.profit;
    term.transactionCount  += 1;

    if (!term.byType[tx.type]) {
      term.byType[tx.type] = { count: 0, totalAmount: 0, totalProfit: 0 };
    }
    term.byType[tx.type].count       += 1;
    term.byType[tx.type].totalAmount += tx.amount;
    term.byType[tx.type].totalProfit += result.profit;

    // ── Cumulative accumulation ────────────────────────────────────────
    cumulativeSummary.totalRevenue      += result.customerCharge;
    cumulativeSummary.totalProviderFees += result.providerFee;
    cumulativeSummary.totalProfit       += result.profit;
    cumulativeSummary.transactionCount  += 1;

    if (!cumulativeSummary.byType[tx.type]) {
      cumulativeSummary.byType[tx.type] = { count: 0, totalAmount: 0, totalProfit: 0 };
    }
    cumulativeSummary.byType[tx.type].count       += 1;
    cumulativeSummary.byType[tx.type].totalAmount += tx.amount;
    cumulativeSummary.byType[tx.type].totalProfit += result.profit;
  }

  // Round terminal totals
  for (const key of Object.keys(terminalSummaries)) {
    const t = terminalSummaries[key];
    t.totalRevenue      = round(t.totalRevenue);
    t.totalProviderFees = round(t.totalProviderFees);
    t.totalProfit       = round(t.totalProfit);
  }

  // Round cumulative totals
  cumulativeSummary.totalRevenue      = round(cumulativeSummary.totalRevenue);
  cumulativeSummary.totalProviderFees = round(cumulativeSummary.totalProviderFees);
  cumulativeSummary.totalProfit       = round(cumulativeSummary.totalProfit);

  return { terminalSummaries, cumulativeSummary };
}


// ──────────────────────────────────────────────────────────────────────────
// Exports (CommonJS for Next.js API routes / Node scripts)
// ──────────────────────────────────────────────────────────────────────────
module.exports = { calculateTransactionProfit, calculateDailySummary };
