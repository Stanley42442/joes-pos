"""
profit_calculator.py

Direct Python port of profit_calculator_logic.js.

Calculates profit for every POS transaction type using rates
the merchant configures in the provider_settings Supabase table.
No rates are hardcoded — the user owns all values.

──────────────────────────────────────────────────────────────────
Expected `settings` dict shape (one row from provider_settings):
──────────────────────────────────────────────────────────────────
{
    "provider_name": "moniepoint",

    # Withdrawals (tiered)
    "withdrawal_tier_step":       5000,   # ₦ interval per tier
    "withdrawal_tier_amount":     100,    # ₦ charge per tier
    "provider_withdrawal_rate":   0.005,  # provider % e.g. 0.5%
    "provider_withdrawal_cap":    100,    # max provider fee ₦
    "provider_withdrawal_min":    10,     # min provider fee ₦

    # Transfers (flat)
    "transfer_customer_charge":   100,
    "transfer_provider_fee":      20,

    # Deposits (flat)
    "deposit_customer_charge":    50,
    "deposit_provider_fee":       10,

    # VAS — commission from provider, no direct customer charge
    "airtime_commission_rate":    0.02,
    "data_commission_rate":       0.02,
    "electricity_commission_rate": 0.01,
    "tv_commission_rate":         0.01,
    "betting_commission_rate":    0.005,
    "bills_commission_rate":      0.01,
    "bills_provider_fee":         0,
}
"""

import logging
import math
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

log = logging.getLogger(__name__)

# Transaction types the pipeline recognises
KNOWN_TYPES = {
    "WITHDRAWAL", "TRANSFER", "DEPOSIT",
    "AIRTIME", "DATA", "ELECTRICITY", "TV", "BETTING", "BILLS",
    "REVERSAL", "UNKNOWN",
}


# ─────────────────────────────────────────────────────────────────
# Internal helpers
# ─────────────────────────────────────────────────────────────────

def _round(value: float) -> float:
    """Round to 2 decimal places using ROUND_HALF_UP (standard accounting)."""
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _get(settings: dict, key: str, default: float = 0.0) -> float:
    """Safely fetch a numeric setting, falling back to default if missing/None."""
    val = settings.get(key)
    if val is None:
        return default
    return float(val)


def _calc_withdrawal_customer_charge(
    amount: float, tier_step: float, tier_amount: float
) -> float:
    """
    Tiered charge: every ₦[tier_step] withdrawn costs ₦[tier_amount].

    Examples (tier_step=5000, tier_amount=100):
        ₦4,999 → ceil(4999/5000)=1 → ₦100
        ₦5,000 → ceil(5000/5000)=1 → ₦100
        ₦5,001 → ceil(5001/5000)=2 → ₦200
    """
    if tier_step <= 0:
        return 0.0
    tiers = math.ceil(amount / tier_step)
    return tiers * tier_amount


def _calc_withdrawal_provider_fee(
    amount: float, rate: float, cap: float, minimum: float = 0.0
) -> float:
    """Percentage-based provider fee with floor and ceiling."""
    raw = amount * rate
    return max(minimum, min(raw, cap))


# ─────────────────────────────────────────────────────────────────
# Core: single transaction
# ─────────────────────────────────────────────────────────────────

def calculate_transaction_profit(
    amount: float,
    transaction_type: str,
    settings: dict[str, Any],
) -> dict[str, Any]:
    """
    Calculate profit breakdown for one transaction.

    Returns a dict with:
        type, amount, customer_charge, provider_fee,
        profit, calculation_method, error (only on unknown type)

    The returned dict maps directly to the transactions table columns.
    """
    t = transaction_type.upper().strip()
    customer_charge = 0.0
    provider_fee    = 0.0
    method          = ""

    # ── Cash Withdrawals ─────────────────────────────────────────
    if t == "WITHDRAWAL":
        customer_charge = _calc_withdrawal_customer_charge(
            amount,
            _get(settings, "withdrawal_tier_step",   5000),
            _get(settings, "withdrawal_tier_amount",  100),
        )
        provider_fee = _calc_withdrawal_provider_fee(
            amount,
            _get(settings, "provider_withdrawal_rate", 0.005),
            _get(settings, "provider_withdrawal_cap",  100),
            _get(settings, "provider_withdrawal_min",  0),
        )
        method = "tiered"

    # ── Transfers ────────────────────────────────────────────────
    elif t == "TRANSFER":
        customer_charge = _get(settings, "transfer_customer_charge", 0)
        provider_fee    = _get(settings, "transfer_provider_fee",    0)
        method          = "flat"

    # ── Deposits ─────────────────────────────────────────────────
    elif t == "DEPOSIT":
        customer_charge = _get(settings, "deposit_customer_charge", 0)
        provider_fee    = _get(settings, "deposit_provider_fee",    0)
        method          = "flat"

    # ── Airtime ──────────────────────────────────────────────────
    elif t == "AIRTIME":
        customer_charge = amount * _get(settings, "airtime_commission_rate", 0)
        provider_fee    = 0.0
        method          = "commission"

    # ── Data bundles ─────────────────────────────────────────────
    elif t == "DATA":
        customer_charge = amount * _get(settings, "data_commission_rate", 0)
        provider_fee    = 0.0
        method          = "commission"

    # ── Electricity / NEPA / PHCN ────────────────────────────────
    elif t in ("ELECTRICITY", "NEPA"):
        customer_charge = amount * _get(settings, "electricity_commission_rate", 0)
        provider_fee    = _get(settings, "bills_provider_fee", 0)
        method          = "commission"

    # ── Cable TV ─────────────────────────────────────────────────
    elif t in ("TV", "DSTV", "GOTV", "STARTIMES"):
        customer_charge = amount * _get(settings, "tv_commission_rate", 0)
        provider_fee    = _get(settings, "bills_provider_fee", 0)
        method          = "commission"

    # ── Betting ──────────────────────────────────────────────────
    elif t == "BETTING":
        customer_charge = amount * _get(settings, "betting_commission_rate", 0)
        provider_fee    = _get(settings, "bills_provider_fee", 0)
        method          = "commission"

    # ── Generic bills ────────────────────────────────────────────
    elif t == "BILLS":
        customer_charge = amount * _get(settings, "bills_commission_rate", 0.01)
        provider_fee    = _get(settings, "bills_provider_fee", 0)
        method          = "commission_generic"

    # ── Reversals (always zero profit — money goes back) ─────────
    elif t == "REVERSAL":
        customer_charge = 0.0
        provider_fee    = 0.0
        method          = "reversal"

    # ── Unknown ──────────────────────────────────────────────────
    else:
        log.warning(
            f"[POS Calculator] Unknown transaction type: '{t}'. "
            f"Profit set to 0. Add it to the calculator if needed."
        )
        return {
            "type":               t,
            "amount":             _round(amount),
            "customer_charge":    0.0,
            "provider_fee":       0.0,
            "profit":             0.0,
            "calculation_method": "unknown",
            "error":              f"Unrecognised transaction type: '{t}'",
        }

    profit = customer_charge - provider_fee

    return {
        "type":               t,
        "amount":             _round(amount),
        "customer_charge":    _round(customer_charge),
        "provider_fee":       _round(provider_fee),
        "profit":             _round(profit),
        "calculation_method": method,
    }


# ─────────────────────────────────────────────────────────────────
# Batch: full day's transactions → per-terminal + cumulative totals
# ─────────────────────────────────────────────────────────────────

def calculate_daily_summary(
    transactions: list[dict[str, Any]],
    settings_by_provider: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """
    Process a full day's extracted transactions and produce:
      - terminal_summaries: per-terminal breakdown keyed by terminal_id (or provider name)
      - cumulative_summary: totals across all terminals

    Args:
        transactions:         List of AI-extracted transaction dicts.
                              Each must have: type, amount, status, provider (str),
                              and optionally terminal_id.

        settings_by_provider: Dict mapping provider name (lowercase) → settings dict.
                              Built by fetching all rows from provider_settings table.
                              e.g. { "moniepoint": {...}, "opay": {...} }

    Returns:
        {
            "terminal_summaries": { "TID001": { ... }, "TID002": { ... } },
            "cumulative_summary": { "total_profit": ..., "by_type": { ... } }
        }
    """
    terminal_summaries: dict[str, dict] = {}

    cumulative: dict[str, Any] = {
        "total_revenue":      0.0,
        "total_provider_fees": 0.0,
        "total_profit":       0.0,
        "transaction_count":  0,
        "by_type":            {},
    }

    for tx in transactions:
        # Only count successful transactions
        if tx.get("status", "").upper() not in ("SUCCESSFUL", "SUCCESS"):
            continue

        provider_key = (tx.get("provider") or "").strip().lower()
        settings = settings_by_provider.get(provider_key)

        if not settings:
            log.warning(
                f"[POS Calculator] No settings found for provider '{provider_key}'. "
                f"Add it to provider_settings in Supabase. Skipping transaction."
            )
            continue

        result = calculate_transaction_profit(
            float(tx.get("amount", 0)),
            tx.get("type", "UNKNOWN"),
            settings,
        )

        # ── Per-terminal accumulation ─────────────────────────────────
        terminal_key = tx.get("terminal_id") or provider_key

        if terminal_key not in terminal_summaries:
            terminal_summaries[terminal_key] = {
                "provider":           tx.get("provider", ""),
                "terminal_id":        tx.get("terminal_id"),
                "total_revenue":      0.0,
                "total_provider_fees": 0.0,
                "total_profit":       0.0,
                "transaction_count":  0,
                "by_type":            {},
            }

        term = terminal_summaries[terminal_key]
        term["total_revenue"]       += result["customer_charge"]
        term["total_provider_fees"] += result["provider_fee"]
        term["total_profit"]        += result["profit"]
        term["transaction_count"]   += 1

        tx_type = result["type"]
        if tx_type not in term["by_type"]:
            term["by_type"][tx_type] = {"count": 0, "total_amount": 0.0, "total_profit": 0.0}
        term["by_type"][tx_type]["count"]        += 1
        term["by_type"][tx_type]["total_amount"] += tx.get("amount", 0)
        term["by_type"][tx_type]["total_profit"] += result["profit"]

        # ── Cumulative accumulation ───────────────────────────────────
        cumulative["total_revenue"]       += result["customer_charge"]
        cumulative["total_provider_fees"] += result["provider_fee"]
        cumulative["total_profit"]        += result["profit"]
        cumulative["transaction_count"]   += 1

        if tx_type not in cumulative["by_type"]:
            cumulative["by_type"][tx_type] = {"count": 0, "total_amount": 0.0, "total_profit": 0.0}
        cumulative["by_type"][tx_type]["count"]        += 1
        cumulative["by_type"][tx_type]["total_amount"] += tx.get("amount", 0)
        cumulative["by_type"][tx_type]["total_profit"] += result["profit"]

    # ── Round all terminal totals ─────────────────────────────────────
    for term in terminal_summaries.values():
        term["total_revenue"]       = _round(term["total_revenue"])
        term["total_provider_fees"] = _round(term["total_provider_fees"])
        term["total_profit"]        = _round(term["total_profit"])

    # ── Round cumulative totals ───────────────────────────────────────
    cumulative["total_revenue"]       = _round(cumulative["total_revenue"])
    cumulative["total_provider_fees"] = _round(cumulative["total_provider_fees"])
    cumulative["total_profit"]        = _round(cumulative["total_profit"])

    return {
        "terminal_summaries": terminal_summaries,
        "cumulative_summary":  cumulative,
    }
