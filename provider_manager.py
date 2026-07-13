"""
provider_manager.py

Loads provider configurations from the `provider_configs` Supabase table and
exposes helpers used by the email pipeline.

This module powers two features:
  1. Dynamic provider registry — sender emails are read from the DB instead of
     being hardcoded, so adding/removing providers in the dashboard settings
     takes effect immediately on the next pipeline run.

  2. Self-adapting schema learning — the first time the AI extracts transactions
     from a new provider, it returns a `_schema_hints` object describing the
     email's field patterns. We store that in `learned_schema` and inject it as
     context hints in every subsequent prompt for that provider, making the AI
     progressively more accurate over time without any manual intervention.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

from supabase import Client

log = logging.getLogger("pos_pipeline")


# ── Provider registry ─────────────────────────────────────────────

def get_active_providers(supabase: Client) -> list[dict]:
    """Return all active provider config rows, ordered by sort_order."""
    result = (
        supabase.table("provider_configs")
        .select("*")
        .eq("is_active", True)
        .order("sort_order")
        .execute()
    )
    return result.data or []


def get_provider_by_sender(supabase: Client, sender_email: str) -> Optional[dict]:
    """
    Find the provider config that matches the given sender email address.
    Returns None if no active provider is configured for this sender.
    """
    sender_lower = sender_email.lower().strip()
    for p in get_active_providers(supabase):
        for s in (p.get("sender_emails") or []):
            if s.lower().strip() == sender_lower:
                return p
    return None


def get_all_authorized_senders(supabase: Client) -> list[str]:
    """
    Return a flat, deduplicated list of all authorized sender emails across
    all active providers.  Used to build the IMAP FROM query.
    """
    seen: set[str] = set()
    result: list[str] = []
    for p in get_active_providers(supabase):
        for s in (p.get("sender_emails") or []):
            normalized = s.lower().strip()
            if normalized and normalized not in seen:
                seen.add(normalized)
                result.append(normalized)
    return result


# ── Schema learning ───────────────────────────────────────────────

def save_learned_schema(supabase: Client, provider_name: str, new_schema: dict) -> None:
    """
    Persist a (newly discovered or updated) parsing schema to provider_configs.
    Increments sample_count so we can track how many emails have been used
    to train this provider's schema.
    """
    try:
        # Fetch current schema to preserve sample_count and learned_at
        existing_row = (
            supabase.table("provider_configs")
            .select("learned_schema")
            .eq("name", provider_name)
            .maybe_single()
            .execute()
        )
        current = (existing_row.data or {}).get("learned_schema") or {}

        # Increment sample counter
        new_schema["sample_count"] = current.get("sample_count", 0) + 1
        new_schema["last_updated"] = datetime.now(timezone.utc).isoformat()
        if "learned_at" not in new_schema and "learned_at" not in current:
            new_schema["learned_at"] = new_schema["last_updated"]
        elif "learned_at" not in new_schema:
            new_schema["learned_at"] = current["learned_at"]

        supabase.table("provider_configs").update(
            {"learned_schema": new_schema}
        ).eq("name", provider_name).execute()

        log.info(
            f"[schema] Saved learned schema for '{provider_name}' "
            f"(sample #{new_schema['sample_count']})"
        )
    except Exception as exc:
        log.warning(f"[schema] Could not save learned schema for '{provider_name}': {exc}")


def increment_schema_sample_count(supabase: Client, provider_name: str, current_schema: dict) -> None:
    """
    Bump sample_count on an existing schema after a successful guided extraction
    (i.e., we already had a schema and used it successfully).
    """
    try:
        updated = dict(current_schema)
        updated["sample_count"] = updated.get("sample_count", 0) + 1
        updated["last_updated"] = datetime.now(timezone.utc).isoformat()
        supabase.table("provider_configs").update(
            {"learned_schema": updated}
        ).eq("name", provider_name).execute()
    except Exception as exc:
        log.warning(f"[schema] Could not increment sample_count for '{provider_name}': {exc}")


# ── Prompt builder ────────────────────────────────────────────────

def build_smart_prompt(base_prompt: str, provider_config: Optional[dict]) -> tuple[str, bool]:
    """
    Enhance the base AI extraction prompt with schema context.

    Returns:
        (enhanced_prompt, is_discovery_mode)

    Two modes:
      GUIDED (is_discovery_mode=False):
        Provider has a learned_schema with at least one prior extraction.
        We inject the field patterns as context so the AI can be more precise.

      DISCOVERY (is_discovery_mode=True):
        First time we see this provider (no learned_schema yet).
        We ask the AI to also return a `_schema_hints` object in its JSON,
        describing the field patterns it found. We'll store that for next time.
    """
    if not provider_config:
        return base_prompt, False

    provider_name = provider_config.get("display_name", provider_config.get("name", "unknown"))
    learned = provider_config.get("learned_schema")

    if learned and learned.get("sample_count", 0) >= 1:
        # ── GUIDED MODE: inject learned field patterns ──────────────
        hints: dict = learned.get("field_patterns", {})
        tx_types: list = learned.get("transaction_types_seen", [])
        email_type: str = learned.get("email_type", "")
        key_ids: list = learned.get("key_identifiers", [])

        context_parts = [
            f"\n\n── PROVIDER CONTEXT: {provider_name} ──────────────",
            f"Email type: {email_type}" if email_type else "",
            f"Known transaction types: {', '.join(tx_types)}" if tx_types else "",
        ]
        if hints:
            context_parts.append("Field extraction patterns:")
            for field, pattern in hints.items():
                context_parts.append(f"  • {field}: {pattern}")
        if key_ids:
            context_parts.append("Key identifiers in this email format:")
            for kid in key_ids:
                context_parts.append(f"  • {kid}")
        context_parts.append("────────────────────────────────────────────────")

        extra = "\n".join(p for p in context_parts if p)
        log.info(
            f"[schema] Using guided prompt for '{provider_name}' "
            f"(schema sample #{learned.get('sample_count', '?')})"
        )
        return base_prompt + extra, False

    else:
        # ── DISCOVERY MODE: ask AI to also return its schema ─────────
        extra = (
            f"\n\n── NEW PROVIDER DISCOVERY: {provider_name} ──────────────\n"
            "This is the first email we have seen from this provider. "
            "Please extract transactions as normal AND include a `_schema_hints` "
            "object at the top level of your JSON response (alongside `transactions`) with:\n"
            "  email_type         — 'notification' (single tx) or 'statement' (batch)\n"
            "  transaction_types_seen — array of transaction type names found in this email\n"
            "  field_patterns     — object mapping field names to how they appear in this\n"
            "                       email (e.g. amount: '₦X,XXX.XX after Amount: label')\n"
            "  key_identifiers    — array of distinctive text patterns that identify this\n"
            "                       email type (e.g. 'Transaction Successful' in subject)\n"
            "────────────────────────────────────────────────────────────"
        )
        log.info(f"[schema] Discovery mode for '{provider_name}' — requesting schema hints from AI")
        return base_prompt + extra, True
