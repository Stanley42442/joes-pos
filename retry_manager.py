"""
retry_manager.py

Manages the failed_extractions retry queue.

When all AI providers fail for an email, instead of losing it the pipeline
calls queue_failed_email(). The email is stored in full and rescheduled
for retry at an off-peak time.

Why off-peak?
  Gemini, Groq, and Together AI are US/EU-hosted services. Their congestion
  peaks during US business hours (13:00–23:00 UTC). The off-peak window
  2am–6am UTC maps to 3am–7am WAT — the middle of the Nigerian night, when
  AI capacity is abundant. Retries at this time have the highest success rate.

Retry schedule per email:
  Attempt 1 (first failure)  → retry in 30 minutes (transient error — quick test)
  Attempt 2                  → retry in 2 hours
  Attempt 3                  → retry at next 2am UTC window
  Attempt 4                  → retry at 2am UTC the following day
  Attempt 5 (MAX_ATTEMPTS)   → give up, send exhaustion alert, leave in queue
                               for manual review

The process_retry_queue() function is called at the START of every normal
pipeline run, so retries happen automatically without any extra cron setup.
A dedicated /retry endpoint is also available for manual triggers.
"""

import logging
from datetime import datetime, timezone, timedelta
from typing import Optional

from supabase import Client

log = logging.getLogger("pos_pipeline")

MAX_ATTEMPTS     = 5
OFF_PEAK_HOUR_UTC = 2   # 2am UTC = 3am WAT (deepest off-peak for US AI services)


# ── Retry timing ──────────────────────────────────────────────────

def calculate_next_retry(attempt_count: int) -> datetime:
    """
    Returns the UTC datetime when this email should next be retried.

    Attempt 1 → +30 min     (quick transient-error check)
    Attempt 2 → +2 hours    (extended outage check)
    Attempt 3 → next 2am UTC (off-peak, best AI availability)
    Attempt 4 → 2am UTC tomorrow
    Attempt 5 → never (exhausted — alert sent, manual review needed)
    """
    now = datetime.now(timezone.utc)

    if attempt_count == 1:
        return now + timedelta(minutes=30)

    if attempt_count == 2:
        return now + timedelta(hours=2)

    # Attempt 3+: schedule for the next 2am UTC window
    extra_days = max(0, attempt_count - 3)          # attempt 3 → +0 days, attempt 4 → +1 day
    candidate  = now.replace(
        hour=OFF_PEAK_HOUR_UTC, minute=0, second=0, microsecond=0
    )
    if candidate <= now:
        candidate += timedelta(days=1)              # today's 2am has passed
    candidate += timedelta(days=extra_days)

    return candidate


# ── Queue operations ──────────────────────────────────────────────

def queue_failed_email(
    supabase: Client,
    email_item: dict,
    provider: Optional[str],
    failure_reason: str,
) -> None:
    """
    Add a failed email to the retry queue, or increment its attempt count
    if it was already queued from a previous run.
    """
    message_id = email_item.get("message_id", "")
    subject    = email_item.get("subject", "No subject")

    try:
        # Check if already queued (previous failed run)
        existing = (
            supabase.table("failed_extractions")
            .select("id, attempt_count")
            .eq("message_id", message_id)
            .eq("resolved", False)
            .maybe_single()
            .execute()
        )

        if existing.data:
            # Bump attempt count and reschedule
            new_count  = existing.data["attempt_count"] + 1
            next_retry = calculate_next_retry(new_count)

            supabase.table("failed_extractions").update({
                "attempt_count":     new_count,
                "failure_reason":    failure_reason,
                "next_retry_at":     next_retry.isoformat(),
                "last_attempted_at": datetime.now(timezone.utc).isoformat(),
            }).eq("id", existing.data["id"]).execute()

            log.info(
                f"[retry] Attempt #{new_count} failed — rescheduled for "
                f"{next_retry.strftime('%Y-%m-%d %H:%M UTC')}: {subject}"
            )

        else:
            # First failure — create new queue row
            next_retry = calculate_next_retry(1)

            supabase.table("failed_extractions").insert({
                "message_id":        message_id,
                "email_item":        _make_serializable(email_item),
                "provider":          provider,
                "subject":           subject,
                "failure_reason":    failure_reason,
                "attempt_count":     1,
                "next_retry_at":     next_retry.isoformat(),
                "last_attempted_at": datetime.now(timezone.utc).isoformat(),
            }).execute()

            log.info(
                f"[retry] Queued for first retry at "
                f"{next_retry.strftime('%Y-%m-%d %H:%M UTC')}: {subject}"
            )

    except Exception as exc:
        log.error(f"[retry] Could not queue failed email '{subject}': {exc}")


def get_emails_due_for_retry(supabase: Client) -> list[dict]:
    """
    Fetch all unresolved failed emails whose retry window has arrived
    and that haven't hit MAX_ATTEMPTS yet.
    """
    now = datetime.now(timezone.utc).isoformat()
    result = (
        supabase.table("failed_extractions")
        .select("*")
        .eq("resolved", False)
        .lte("next_retry_at", now)
        .lt("attempt_count", MAX_ATTEMPTS)
        .order("next_retry_at")
        .execute()
    )
    return result.data or []


def get_exhausted_emails(supabase: Client) -> list[dict]:
    """Emails that have hit MAX_ATTEMPTS and still couldn't be extracted."""
    result = (
        supabase.table("failed_extractions")
        .select("id, subject, provider, attempt_count, last_attempted_at, failure_reason")
        .eq("resolved", False)
        .gte("attempt_count", MAX_ATTEMPTS)
        .execute()
    )
    return result.data or []


def mark_resolved(supabase: Client, record_id: str) -> None:
    """Mark a retry record as successfully resolved."""
    supabase.table("failed_extractions").update({
        "resolved":   True,
        "resolved_at": datetime.now(timezone.utc).isoformat(),
    }).eq("id", record_id).execute()


def get_queue_summary(supabase: Client) -> dict:
    """Return pending/exhausted counts for the dashboard or alert checks."""
    pending   = (
        supabase.table("failed_extractions")
        .select("id", count="exact")
        .eq("resolved", False)
        .lt("attempt_count", MAX_ATTEMPTS)
        .execute()
    )
    exhausted = (
        supabase.table("failed_extractions")
        .select("id", count="exact")
        .eq("resolved", False)
        .gte("attempt_count", MAX_ATTEMPTS)
        .execute()
    )
    return {
        "pending_retries": pending.count  or 0,
        "exhausted":       exhausted.count or 0,
    }


# ── Retry processor ───────────────────────────────────────────────

def process_retry_queue(
    supabase: Client,
    settings_by_provider: dict,
) -> dict:
    """
    Process all emails currently due for retry.

    Called at the start of every normal pipeline run AND from the /retry
    endpoint. Runs the same AI extraction waterfall as the main pipeline.

    Returns a summary dict: { retried, resolved, still_failed }
    """
    from pipeline_architecture import extract_pos_data_with_fallback
    from ai_extraction_prompt   import POS_EXTRACTION_PROMPT
    from profit_calculator      import calculate_transaction_profit
    from provider_manager       import build_smart_prompt, get_provider_by_sender
    from alert_manager          import send_alert, AlertType

    due = get_emails_due_for_retry(supabase)
    if not due:
        log.info("[retry] No emails due for retry right now.")
        return {"retried": 0, "resolved": 0, "still_failed": 0}

    log.info(f"[retry] {len(due)} email(s) due for retry.")
    retried = resolved = still_failed = 0

    for record in due:
        email_item  = record["email_item"]        # restored from JSONB
        subject     = record.get("subject", "")
        provider    = record.get("provider")
        record_id   = record["id"]
        attempt_num = record["attempt_count"] + 1

        log.info(f"[retry] Attempt #{attempt_num}: {subject}")
        retried += 1

        # Look up current provider config for schema hints
        provider_config  = get_provider_by_sender(supabase, email_item.get("sender", ""))
        smart_prompt, _  = build_smart_prompt(POS_EXTRACTION_PROMPT, provider_config)

        result = extract_pos_data_with_fallback(email_item, smart_prompt)

        if result is None:
            # Still failing — update queue
            queue_failed_email(
                supabase, email_item, provider,
                f"Retry attempt #{attempt_num} failed — all AI providers still unavailable"
            )
            still_failed += 1
            log.warning(f"[retry] Still failing after attempt #{attempt_num}: {subject}")
            continue

        # ── Success — save transactions ───────────────────────────
        transactions = result.get("transactions", [])
        settings     = settings_by_provider.get(provider or "")
        rows_to_insert = []

        for tx in transactions:
            if tx.get("status", "").upper() not in ("SUCCESS", "SUCCESSFUL"):
                continue

            profit_data = (
                calculate_transaction_profit(
                    amount=float(tx.get("amount", 0)),
                    transaction_type=tx.get("type", "UNKNOWN"),
                    settings=settings,
                )
                if settings else
                {"customer_charge": 0.0, "provider_fee": 0.0, "calculation_method": "unknown"}
            )

            direction_raw = tx.get("direction", "")
            direction = direction_raw.strip().upper() if direction_raw in ("DEBIT", "CREDIT", "debit", "credit") else None

            rows_to_insert.append({
                "processed_email_id":    None,
                "terminal_id":           tx.get("terminal_id"),
                "provider":              provider,
                "transaction_type":      tx.get("type", "UNKNOWN"),
                "direction":             direction,
                "amount":                float(tx.get("amount", 0)),
                "status":                "SUCCESSFUL",
                "transaction_date":      tx.get("date") or email_item.get("email_date"),
                "transaction_reference": tx.get("reference"),
                "customer_charge":       profit_data["customer_charge"],
                "provider_fee":          profit_data["provider_fee"],
                "calculation_method":    profit_data.get("calculation_method"),
                "raw_data":              tx,
            })

        if rows_to_insert:
            CHUNK = 500
            for i in range(0, len(rows_to_insert), CHUNK):
                supabase.table("transactions").upsert(
                    rows_to_insert[i:i + CHUNK],
                    on_conflict="transaction_reference,transaction_date,provider",
                    ignore_duplicates=True,
                ).execute()

        mark_resolved(supabase, record_id)
        resolved += 1

        send_alert(
            AlertType.RETRY_RESOLVED,
            f"Retry succeeded: {subject}",
            f"Previously failed email was successfully processed on attempt #{attempt_num}.",
            context={"provider": provider, "transactions_saved": len(rows_to_insert)},
            force=True,   # always send a success notification (not rate-limited)
        )
        log.info(
            f"[retry] Resolved — {len(rows_to_insert)} transaction(s) saved: {subject}"
        )

    log.info(
        f"[retry] Done. retried={retried} resolved={resolved} still_failed={still_failed}"
    )
    return {"retried": retried, "resolved": resolved, "still_failed": still_failed}


# ── Helpers ───────────────────────────────────────────────────────

def _make_serializable(email_item: dict) -> dict:
    """
    Strip non-JSON-serializable fields (raw_bytes in attachments)
    before storing in JSONB. content_text is preserved so AI can
    still read attachment contents on retry.
    """
    safe = dict(email_item)
    safe["attachments"] = [
        {k: v for k, v in att.items() if k != "raw_bytes"}
        for att in safe.get("attachments", [])
    ]
    return safe
