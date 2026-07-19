"""
profit_calculator.py

Calculates profit for every POS transaction type using rates
the merchant configures in the provider_settings Supabase table.
No rates are hardcoded — the user owns all values.

──────────────────────────────────────────────────────────────────
Column names match provider_settings exactly:
──────────────────────────────────────────────────────────────────
Fee type selectors (stored as 'flat' or 'tiered'):
    withdrawal_fee_type   — default 'tiered'
    transfer_fee_type     — default 'flat'
    deposit_fee_type      — default 'flat'

Withdrawals:
    TIERED mode (withdrawal_fee_type = 'tiered'):
        withdrawal_customer_charge_per_tier   ₦ charge per tier band
        withdrawal_tier_step                  ₦ width of one tier band
        withdrawal_provider_fee_percentage    provider's % of amount
        withdrawal_provider_fee_flat          cap on provider fee (0 = no cap)
    FLAT mode (withdrawal_fee_type = 'flat'):
        withdrawal_customer_charge            flat ₦ charge to customer
        withdrawal_provider_fee               flat ₦ fee from provider

Transfers:
    FLAT mode (transfer_fee_type = 'flat'):
        transfer_customer_charge / transfer_provider_fee
    TIERED mode (transfer_fee_type = 'tiered'):
        transfer_customer_charge_per_tier / transfer_tier_step
        transfer_provider_fee_percentage  / transfer_provider_fee_flat

Deposits:
    FLAT mode (deposit_fee_type = 'flat'):
        deposit_customer_charge / deposit_provider_fee
    TIERED mode (deposit_fee_type = 'tiered'):
        deposit_customer_charge_per_tier / deposit_tier_step
        deposit_provider_fee_percentage  / deposit_provider_fee_flat

VAS (commission from provider — stored as decimals, e.g. 0.005 = 0.5%):
    airtime_commission_percentage
    data_commission_percentage
    electricity_commission_percentage
    tv_commission_percentage
    betting_commission_percentage
    bills_commission_percentage
"""

import logging
import math
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

log = logging.getLogger(__name__)

KNOWN_TYPES = {
    "WITHDRAWAL", "TRANSFER", "DEPOSIT",
    "AIRTIME", "DATA", "ELECTRICITY", "TV", "BETTING", "BILLS",
    "INTERNAL", "REVERSAL", "UNKNOWN",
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
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _get_fee_type(settings: dict, key: str, default: str) -> str:
    """Safely fetch a fee_type setting ('flat' or 'tiered'), returning default if missing."""
    val = settings.get(key)
    if val in ("flat", "tiered"):
        return val
    return default


def _calc_tiered_customer_charge(
    amount: float, tier_step: float, charge_per_tier: float
) -> float:
    """
    Tiered charge: every ₦[tier_step] costs ₦[charge_per_tier].

    Examples (tier_step=5000, charge_per_tier=100):
        ₦4,999 → ceil(4999/5000)=1 → ₦100
        ₦5,000 → ceil(5000/5000)=1 → ₦100
        ₦5,001 → ceil(5001/5000)=2 → ₦200
    """
    if tier_step <= 0:
        return 0.0
    tiers = math.ceil(amount / tier_step)
    return tiers * charge_per_tier


def _calc_tiered_provider_fee(
    amount: float, rate: float, cap: float, minimum: float = 0.0
) -> float:
    """
    Percentage-based provider fee with optional floor and ceiling.
    cap=0 means no cap is applied (unlimited).
    """
    raw = amount * rate
    if cap > 0:
        raw = min(raw, cap)
    return max(minimum, raw)


# ─────────────────────────────────────────────────────────────────
# Per-type calculators (flat and tiered)
# ─────────────────────────────────────────────────────────────────

def _calc_flat(
    settings: dict, charge_key: str, fee_key: str
) -> tuple[float, float]:
    """Returns (customer_charge, provider_fee) for flat-rate types."""
    return (
        _get(settings, charge_key, 0),
        _get(settings, fee_key,    0),
    )


def _calc_tiered(
    amount: float,
    settings: dict,
    charge_per_tier_key: str,
    tier_step_key: str,
    provider_pct_key: str,
    provider_cap_key: str,
) -> tuple[float, float]:
    """Returns (customer_charge, provider_fee) for tiered types."""
    customer_charge = _calc_tiered_customer_charge(
        amount,
        _get(settings, tier_step_key,        5000),
        _get(settings, charge_per_tier_key,   100),
    )
    provider_fee = _calc_tiered_provider_fee(
        amount,
        _get(settings, provider_pct_key,  0.005),
        _get(settings, provider_cap_key,  0),
    )
    return customer_charge, provider_fee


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
    All key names in `settings` must match provider_settings DB columns exactly.
    """
    t = transaction_type.upper().strip()
    customer_charge = 0.0
    provider_fee    = 0.0
    method          = ""

    # ── Cash Withdrawals ─────────────────────────────────────────
    if t == "WITHDRAWAL":
        fee_type = _get_fee_type(settings, "withdrawal_fee_type", "tiered")
        if fee_type == "flat":
            customer_charge, provider_fee = _calc_flat(
                settings,
                "withdrawal_customer_charge",
                "withdrawal_provider_fee",
            )
            method = "flat"
        else:
            customer_charge, provider_fee = _calc_tiered(
                amount, settings,
                "withdrawal_customer_charge_per_tier",
                "withdrawal_tier_step",
                "withdrawal_provider_fee_percentage",
                "withdrawal_provider_fee_flat",
            )
            method = "tiered"

    # ── Transfers ────────────────────────────────────────────────
    elif t == "TRANSFER":
        fee_type = _get_fee_type(settings, "transfer_fee_type", "flat")
        if fee_type == "tiered":
            customer_charge, provider_fee = _calc_tiered(
                amount, settings,
                "transfer_customer_charge_per_tier",
                "transfer_tier_step",
                "transfer_provider_fee_percentage",
                "transfer_provider_fee_flat",
            )
            method = "tiered"
        else:
            customer_charge, provider_fee = _calc_flat(
                settings,
                "transfer_customer_charge",
                "transfer_provider_fee",
            )
            method = "flat"

    # ── Deposits ─────────────────────────────────────────────────
    elif t == "DEPOSIT":
        fee_type = _get_fee_type(settings, "deposit_fee_type", "flat")
        if fee_type == "tiered":
            customer_charge, provider_fee = _calc_tiered(
                amount, settings,
                "deposit_customer_charge_per_tier",
                "deposit_tier_step",
                "deposit_provider_fee_percentage",
                "deposit_provider_fee_flat",
            )
            method = "tiered"
        else:
            customer_charge, provider_fee = _calc_flat(
                settings,
                "deposit_customer_charge",
                "deposit_provider_fee",
            )
            method = "flat"

    # ── Airtime ──────────────────────────────────────────────────
    elif t == "AIRTIME":
        customer_charge = amount * _get(settings, "airtime_commission_percentage", 0)
        provider_fee    = 0.0
        method          = "commission"

    # ── Data bundles ─────────────────────────────────────────────
    elif t == "DATA":
        customer_charge = amount * _get(settings, "data_commission_percentage", 0)
        provider_fee    = 0.0
        method          = "commission"

    # ── Electricity / NEPA / PHCN ────────────────────────────────
    elif t in ("ELECTRICITY", "NEPA"):
        customer_charge = amount * _get(settings, "electricity_commission_percentage", 0)
        provider_fee    = 0.0
        method          = "commission"

    # ── Cable TV ─────────────────────────────────────────────────
    elif t in ("TV", "DSTV", "GOTV", "STARTIMES"):
        customer_charge = amount * _get(settings, "tv_commission_percentage", 0)
        provider_fee    = 0.0
        method          = "commission"

    # ── Betting ──────────────────────────────────────────────────
    elif t == "BETTING":
        customer_charge = amount * _get(settings, "betting_commission_percentage", 0)
        provider_fee    = 0.0
        method          = "commission"

    # ── Generic bills ────────────────────────────────────────────
    elif t == "BILLS":
        customer_charge = amount * _get(settings, "bills_commission_percentage", 0)
        provider_fee    = 0.0
        method          = "commission_generic"

    # ── Internal / bank-imposed (OWealth cycle, levies, USSD fees) ──────
    # These are Joe's own account mechanics or bank charges — NOT customer
    # service fees. Always zero profit so they don't inflate earnings.
    elif t == "INTERNAL":
        customer_charge = 0.0
        provider_fee    = 0.0
        method          = "internal"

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
    """
    terminal_summaries: dict[str, dict] = {}

    cumulative: dict[str, Any] = {
        "total_revenue":       0.0,
        "total_provider_fees": 0.0,
        "total_profit":        0.0,
        "transaction_count":   0,
        "by_type":             {},
    }

    for tx in transactions:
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

        # ── Per-terminal accumulation ──────────────────────────────
        terminal_key = tx.get("terminal_id") or provider_key

        if terminal_key not in terminal_summaries:
            terminal_summaries[terminal_key] = {
                "provider":            tx.get("provider", ""),
                "terminal_id":         tx.get("terminal_id"),
                "total_revenue":       0.0,
                "total_provider_fees": 0.0,
                "total_profit":        0.0,
                "transaction_count":   0,
                "by_type":             {},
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

        # ── Cumulative accumulation ────────────────────────────────
        cumulative["total_revenue"]       += result["customer_charge"]
        cumulative["total_provider_fees"] += result["provider_fee"]
        cumulative["total_profit"]        += result["profit"]
        cumulative["transaction_count"]   += 1

        if tx_type not in cumulative["by_type"]:
            cumulative["by_type"][tx_type] = {"count": 0, "total_amount": 0.0, "total_profit": 0.0}
        cumulative["by_type"][tx_type]["count"]        += 1
        cumulative["by_type"][tx_type]["total_amount"] += tx.get("amount", 0)
        cumulative["by_type"][tx_type]["total_profit"] += result["profit"]

    # ── Round all terminal totals ──────────────────────────────────
    for term in terminal_summaries.values():
        term["total_revenue"]       = _round(term["total_revenue"])
        term["total_provider_fees"] = _round(term["total_provider_fees"])
        term["total_profit"]        = _round(term["total_profit"])

    # ── Round cumulative totals ────────────────────────────────────
    cumulative["total_revenue"]       = _round(cumulative["total_revenue"])
    cumulative["total_provider_fees"] = _round(cumulative["total_provider_fees"])
    cumulative["total_profit"]        = _round(cumulative["total_profit"])

    return {
        "terminal_summaries": terminal_summaries,
        "cumulative_summary":  cumulative,
    }
