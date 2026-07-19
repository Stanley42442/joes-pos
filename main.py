#!/usr/bin/env python3
"""
POS Dashboard — Pipeline Runner

Two execution modes:

  CLI mode  (local testing, manual runs):
      python3 main.py

  Server mode (Render deployment, called by Supabase Edge Function):
      python3 main.py --serve
"""

import gc
import os
import sys
import hmac
import hashlib
import logging
import asyncio
import time
from datetime import datetime, timezone, date
from typing import Optional

# ── Logging ──────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("pos_pipeline")


# ── Environment validation ────────────────────────────────────────
def validate_env() -> list[str]:
    required = [
        "GMAIL_ADDRESS",
        "GMAIL_APP_PASSWORD",
        "SUPABASE_URL",
        "SUPABASE_SERVICE_KEY",
    ]
    ai_keys = ["GEMINI_API_KEY", "GROQ_API_KEY", "CEREBRAS_API_KEY"]
    missing = [k for k in required if not os.environ.get(k)]
    if not any(os.environ.get(k) for k in ai_keys):
        missing.append("(one of GEMINI_API_KEY / GROQ_API_KEY / TOGETHER_API_KEY)")
    return missing


# ── Core pipeline ─────────────────────────────────────────────────
def run_pipeline(
    since_date: Optional[str] = None,
    debug_html: bool = False,
    force: bool = False,
) -> dict:
    """
    Run the full email → AI → DB pipeline.

    Args:
        since_date: Optional ISO date string "YYYY-MM-DD". When provided the
                    IMAP search fetches emails from that date onwards, enabling
                    backfilling of historical data. Defaults to today.
        debug_html: When True, the raw HTML of each email body is logged so you
                    can inspect the structure and build rule-based parsers.
                    Only use for a single short debug run — output is verbose.
        force:      When True AND since_date is set, deletes processed_emails
                    records for emails with email_date >= since_date before
                    running, allowing already-processed emails to be re-ingested.
                    Use this to recover from a failed run that marked emails as
                    processed before extraction completed.
    """
    from dynamic_email_retriever import retrieve_pos_emails
    from pipeline_architecture import extract_pos_data_with_fallback
    from ai_extraction_prompt import POS_EXTRACTION_PROMPT
    from profit_calculator import calculate_transaction_profit
    from opay_statement_parser import has_opay_statement_attachment, parse_opay_statement
    from provider_manager import (
        get_provider_by_sender,
        build_smart_prompt,
        save_learned_schema,
        increment_schema_sample_count,
    )
    from alert_manager import send_alert, AlertType
    from retry_manager import (
        queue_failed_email,
        process_retry_queue,
        get_exhausted_emails,
        get_queue_summary,
    )
    from supabase import create_client

    supabase = create_client(
        os.environ["SUPABASE_URL"],
        os.environ["SUPABASE_SERVICE_KEY"],
    )

    # Providers that have a dedicated rule-based parser (faster, more reliable).
    # All other providers fall through to AI extraction.
    RULE_BASED_PROVIDERS: set[str] = {"opay"}

    start = datetime.now(timezone.utc)
    log.info("=" * 55)
    log.info("POS Pipeline starting")
    if since_date:
        log.info(f"Backfill mode — fetching emails since {since_date}")
    if debug_html:
        log.info("DEBUG HTML mode enabled — raw email HTML will be logged")
    log.info("=" * 55)

    try:
        return _run_pipeline_inner(
            supabase, since_date, debug_html, force,
            RULE_BASED_PROVIDERS, start,
            retrieve_pos_emails, extract_pos_data_with_fallback,
            POS_EXTRACTION_PROMPT, calculate_transaction_profit,
            has_opay_statement_attachment, parse_opay_statement,
            get_provider_by_sender, build_smart_prompt,
            save_learned_schema, increment_schema_sample_count,
            send_alert, AlertType,
            queue_failed_email, process_retry_queue,
            get_exhausted_emails, get_queue_summary,
        )
    except Exception as exc:
        log.exception("Pipeline crashed with an unhandled exception")
        send_alert(
            AlertType.PIPELINE_CRASH,
            "Pipeline crashed — unhandled exception",
            str(exc),
            force=True,
        )
        raise


def _run_pipeline_inner(
    supabase, since_date, debug_html, force,
    RULE_BASED_PROVIDERS, start,
    retrieve_pos_emails, extract_pos_data_with_fallback,
    POS_EXTRACTION_PROMPT, calculate_transaction_profit,
    has_opay_statement_attachment, parse_opay_statement,
    get_provider_by_sender, build_smart_prompt,
    save_learned_schema, increment_schema_sample_count,
    send_alert, AlertType,
    queue_failed_email, process_retry_queue,
    get_exhausted_emails, get_queue_summary,
) -> dict:
    """Inner pipeline — called by run_pipeline, wrapped in a crash-alert try/except."""

    # ── Force-clear processed_emails for the date range ──────────
    # When force=True and since_date is set, we delete processed_emails rows
    # whose email_date falls on or after since_date. This lets the pipeline
    # re-ingest emails that were marked processed before extraction completed
    # (e.g. a run that crashed mid-way through after marking but before saving).
    if force and since_date:
        log.info(f"Force mode — clearing processed_emails records with email_date >= {since_date}")
        try:
            deleted = supabase.table("processed_emails").delete().gte(
                "email_date", since_date
            ).execute()
            count = len(deleted.data) if deleted.data else 0
            log.info(f"Force mode — cleared {count} processed_emails record(s)")
        except Exception as exc:
            log.warning(f"Force mode — could not clear processed_emails: {exc}")

    # ── Step 0: Process retry queue ───────────────────────────────
    # Run before fetching new emails so that off-peak retries resolve
    # as early as possible. Uses the same AI waterfall as normal extraction.
    log.info("Step 0 — Processing retry queue...")
    settings_rows_pre = supabase.table("provider_settings").select("*").execute()
    settings_pre      = {r["provider_name"].lower(): r for r in (settings_rows_pre.data or [])}
    retry_summary     = process_retry_queue(supabase, settings_pre)
    if retry_summary["retried"] > 0:
        log.info(
            f"Step 0 complete — retried={retry_summary['retried']} "
            f"resolved={retry_summary['resolved']} "
            f"still_failed={retry_summary['still_failed']}"
        )

    # ── Step 1: Fetch emails ──────────────────────────────────────
    emails = retrieve_pos_emails(
        user_id="default_user",
        since_date=since_date,
        debug_html=debug_html,
    )
    log.info(f"Step 1 complete — {len(emails)} new settlement email(s) fetched")

    if not emails:
        log.info("No new emails. Pipeline exiting early.")
        _record_pipeline_run(supabase, "success", {
            "emails_processed": 0,
            "transactions_saved": 0,
            "message": "No new settlement emails found",
        })
        return {
            "status": "ok",
            "emails_processed": 0,
            "transactions_saved": 0,
            "duration_seconds": 0.0,
            "message": "No new settlement emails found",
        }

    # ── Step 2: Load provider settings once ──────────────────────
    settings_rows = supabase.table("provider_settings").select("*").execute()
    settings_by_provider = {
        row["provider_name"].lower(): row
        for row in (settings_rows.data or [])
    }

    # ── Step 3: Process emails in memory-safe batches ────────────
    # Each email dict holds extracted PDF text + body in RAM.  On a 512MB
    # Render instance, loading all emails at once before processing any of
    # them causes OOM mid-backfill.  We process BATCH_SIZE at a time, then
    # explicitly free each email's content and force a GC cycle before the
    # next batch.  BATCH_SIZE=10 keeps peak RSS well below 400MB even with
    # large OPay statement PDFs.
    BATCH_SIZE   = 10
    total_emails = 0
    total_saved  = 0
    errors       = []
    ai_used      = None

    for batch_start in range(0, len(emails), BATCH_SIZE):
        batch = emails[batch_start : batch_start + BATCH_SIZE]
        batch_num = batch_start // BATCH_SIZE + 1
        total_batches = (len(emails) + BATCH_SIZE - 1) // BATCH_SIZE
        log.info(
            f"── Batch {batch_num}/{total_batches} "
            f"(emails {batch_start + 1}–{batch_start + len(batch)} of {len(emails)}) ──"
        )

        for email_item in batch:
          try:
            subject     = email_item.get("subject", "No subject")
            sender      = email_item.get("sender", "")
            attachments = email_item.get("attachments", [])
            log.info(f"Processing email: {subject}")

            # ── Look up provider config from the dynamic registry ─────────
            provider_config  = get_provider_by_sender(supabase, sender)
            provider         = provider_config["name"] if provider_config else _detect_provider(sender, settings_by_provider)
            parsing_strategy = (provider_config or {}).get("parsing_strategy", "email_body")

            log.info(f"  Provider: {provider or 'unknown'} | Strategy: {parsing_strategy}")

            # ── Route 1: Webhook-only provider — skip email entirely ───────
            if parsing_strategy == "webhook":
                log.info(f"  Skipping email — {provider} uses webhook for real-time data")
                continue

            # ── Route 2: Rule-based attachment parser (e.g. OPay) ─────────
            elif (
                parsing_strategy == "attachment"
                and provider in RULE_BASED_PROVIDERS
                and has_opay_statement_attachment(attachments)
            ):
                transactions = parse_opay_statement(attachments)
                if not transactions:
                    log.warning(
                        f"  Rule-based parser returned 0 transactions for '{subject}' "
                        f"— falling back to AI extraction"
                    )
                    # Fall through to AI extraction below rather than giving up.
                    # This handles statement formats the rule-based parser doesn't
                    # recognise yet (e.g. account-statement PDFs vs Transaction Reports).
                    smart_prompt, is_discovery = build_smart_prompt(POS_EXTRACTION_PROMPT, provider_config)
                    result = extract_pos_data_with_fallback(email_item, smart_prompt)
                    if result is None:
                        errors.append(f"Rule-based parser AND AI both failed: {subject}")
                        queue_failed_email(
                            supabase, email_item, provider,
                            "Rule-based parser returned 0 transactions; AI also failed",
                        )
                        send_alert(
                            AlertType.FORMAT_CHANGE,
                            f"Rule-based parser + AI both failed — manual review needed",
                            f"Provider: {provider} | Subject: {subject}",
                            context={
                                "provider":   provider or "unknown",
                                "subject":    subject,
                                "email_date": email_item.get("email_date"),
                                "action":     "Check Render logs. Parser may need updating.",
                            },
                        )
                        continue
                    transactions = result.get("transactions", [])
                    ai_used = result.get("provider_used")
                    log.info(
                        f"  AI fallback extracted {len(transactions)} transaction(s) "
                        f"via {ai_used}"
                    )

                    # ── Adaptive schema learning (rule-based missed, AI succeeded) ──
                    # Record what the AI learned so the guided prompt improves next run,
                    # and flag that the rule-based parser may need updating.
                    if transactions and provider_config:
                        schema_hints = result.get("_schema_hints") or {}
                        # Annotate with context so humans know why this was stored
                        schema_hints["rule_based_failed"]     = True
                        schema_hints["ai_recovered"]          = True
                        schema_hints["ai_provider_succeeded"] = ai_used
                        schema_hints["recovered_tx_count"]    = len(transactions)
                        schema_hints["recovered_subject"]     = subject
                        schema_hints["provider"]              = provider
                        save_learned_schema(supabase, provider, schema_hints)
                        log.info(
                            f"  Adaptive learning: rule-based missed {len(transactions)} "
                            f"transaction(s) — AI schema hints saved for '{provider}' "
                            f"to improve future runs."
                        )
                else:
                    log.info(f"  Rule-based parser: {len(transactions)} transactions")

            # ── Route 3: AI extraction (all other providers / strategies) ──
            # This covers:
            #   • email_body providers (AI reads the body text)
            #   • attachment providers without a rule-based parser yet
            #     (attachment text is already embedded in email_item by the retriever)
            #   • new/unknown providers — AI discovers the schema automatically
            else:
                smart_prompt, is_discovery = build_smart_prompt(POS_EXTRACTION_PROMPT, provider_config)
                result = extract_pos_data_with_fallback(email_item, smart_prompt)
                if result is None:
                    # All AI providers failed — queue for off-peak retry
                    errors.append(f"AI extraction failed for: {subject}")
                    queue_failed_email(
                        supabase, email_item, provider,
                        "All AI providers failed (Gemini + Groq + Together AI)",
                    )
                    send_alert(
                        AlertType.AI_ALL_FAILED,
                        "AI extraction failed — email queued for retry",
                        f"All 3 AI providers failed for: {subject}",
                        context={
                            "provider": provider or "unknown",
                            "email_date": email_item.get("email_date"),
                            "will_retry_at": "next off-peak window (2am UTC)",
                        },
                    )
                    continue

                transactions = result.get("transactions", [])
                ai_used = result.get("_meta", {}).get("extracted_by", ai_used)

                # ── Schema learning ───────────────────────────────────────
                if provider_config:
                    if is_discovery:
                        # First extraction — check if AI returned schema hints
                        schema_hints = result.get("_schema_hints")
                        if schema_hints and isinstance(schema_hints, dict):
                            # Enrich with provider metadata before storing
                            schema_hints["provider"] = provider
                            save_learned_schema(supabase, provider, schema_hints)
                            log.info(
                                f"  Schema discovery complete for '{provider}' — "
                                f"{len(schema_hints.get('field_patterns', {}))} field pattern(s) learned"
                            )
                        else:
                            log.info(
                                f"  Discovery mode: AI did not return _schema_hints for '{provider}'. "
                                f"Will retry on next email."
                            )
                    else:
                        # Subsequent extraction — just bump the sample counter
                        existing_schema = provider_config.get("learned_schema") or {}
                        if existing_schema:
                            increment_schema_sample_count(supabase, provider, existing_schema)


            # ── Update the processed_emails row (upsert — idempotent) ─────
            email_row = supabase.table("processed_emails").upsert({
                "message_id":        email_item["message_id"],
                "sender_email":      email_item.get("sender"),
                "email_date":        email_item.get("email_date"),
                "email_time":        email_item.get("email_time"),
                "provider":          provider,
                "subject":           email_item.get("subject"),
                "has_attachments":   email_item.get("has_attachments", False),
                "transaction_count": len(transactions),
                "processing_status": "success",
                "ai_provider_used":  ai_used,
            }, on_conflict="message_id").execute()

            processed_email_id = email_row.data[0]["id"]

            # Get settings for this provider
            settings = settings_by_provider.get(provider or "")

            saved = 0
            rows_to_insert = []

            for tx in transactions:
                status = tx.get("status", "").upper()
                if status not in ("SUCCESS", "SUCCESSFUL"):
                    continue

                if not settings:
                    log.warning(f"No provider_settings for '{provider}' — skipping profit calc")
                    profit_data = {
                        "customer_charge":    0.0,
                        "provider_fee":       0.0,
                        "profit":             0.0,
                        "calculation_method": "unknown",
                    }
                else:
                    profit_data = calculate_transaction_profit(
                        amount=float(tx.get("amount", 0)),
                        transaction_type=tx.get("type", "UNKNOWN"),
                        settings=settings,
                    )

                direction_raw = tx.get("direction")
                direction = None
                if isinstance(direction_raw, str):
                    d = direction_raw.strip().upper()
                    if d in ("DEBIT", "CREDIT"):
                        direction = d

                rows_to_insert.append({
                    "processed_email_id":    processed_email_id,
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

            # ── Single batched upsert — one HTTP round-trip for all rows ──
            # Supabase PostgREST accepts arrays; chunk at 500 rows to stay
            # within request-size limits for very large statement imports.
            CHUNK = 500
            for i in range(0, len(rows_to_insert), CHUNK):
                chunk = rows_to_insert[i:i + CHUNK]
                supabase.table("transactions").upsert(
                    chunk,
                    on_conflict="transaction_reference,transaction_date,provider",
                    ignore_duplicates=True,
                ).execute()
                saved += len(chunk)
                log.info(f"  Batch upsert {i + 1}–{i + len(chunk)} of {len(rows_to_insert)}: ok")

            total_saved  += saved
            total_emails += 1
            log.info(f"Email processed — {saved} transaction(s) saved")
            # Only sleep for AI-processed emails (rate-limit guard for Groq/Gemini)
            if ai_used:
                time.sleep(3)

          except Exception as e:
            log.exception(f"Error processing email: {email_item.get('subject')}")
            errors.append(str(e))

          finally:
            # ── Free this email's content immediately after processing ──
            # body text + attachment content_text can be several MB for large
            # OPay statement PDFs.  Clearing them here lets Python reclaim
            # that memory before the next email is worked on.
            email_item["body"]        = None
            email_item["attachments"] = []

        # ── Between-batch memory reclaim ─────────────────────────────
        # After every BATCH_SIZE emails, drop references to the batch and
        # force a GC cycle.  This gives Render a chance to reclaim freed
        # pages before the next batch starts, keeping peak RSS flat.
        del batch
        gc.collect()
        if batch_start + BATCH_SIZE < len(emails):
            log.info("Batch complete — GC collected, pausing 2s before next batch")
            time.sleep(2)

    duration = round((datetime.now(timezone.utc) - start).total_seconds(), 2)
    summary = {
        "status":              "ok" if not errors else "failed",
        "emails_processed":    total_emails,
        "transactions_saved":  total_saved,
        "errors":              errors,
        "ai_provider_used":    ai_used,
        "duration_seconds":    duration,
        "completed_at":        datetime.now(timezone.utc).isoformat(),
    }

    _record_pipeline_run(supabase, summary["status"], summary)

    # ── Post-run: alert on exhausted retry queue ──────────────────
    # Emails that have hit MAX_ATTEMPTS need a developer's eye —
    # they may need a rule-based parser, a manual DB fix, or provider outreach.
    try:
        exhausted = get_exhausted_emails(supabase)
        if exhausted:
            subjects = ", ".join(e.get("subject", "?") for e in exhausted[:3])
            if len(exhausted) > 3:
                subjects += f" (+{len(exhausted) - 3} more)"
            send_alert(
                AlertType.RETRY_EXHAUSTED,
                f"{len(exhausted)} email(s) exhausted all retry attempts",
                f"These emails could not be processed after {5} attempts and need manual review.",
                context={
                    "emails":  subjects,
                    "action":  "Check failed_extractions table in Supabase. "
                               "May need a rule-based parser or manual reprocessing.",
                },
            )
    except Exception as exc:
        log.warning(f"Could not check exhausted queue: {exc}")

    log.info("=" * 55)
    log.info(f"Pipeline complete — {summary}")
    log.info("=" * 55)
    return summary


def _detect_provider(sender_email: str, settings_by_provider: dict) -> Optional[str]:
    """
    Fallback: guess provider from sender email when provider_configs lookup fails.
    Primary detection is done via provider_manager.get_provider_by_sender().
    """
    sender = sender_email.lower()
    for provider_key in settings_by_provider:
        if provider_key in sender:
            return provider_key
    if "moniepoint" in sender: return "moniepoint"
    if "opay"       in sender: return "opay"
    if "palmpay"    in sender: return "palmpay"
    return None


def _record_pipeline_run(supabase, status: str, result: dict) -> None:
    try:
        supabase.table("pipeline_runs").insert({
            "status":       status,
            "triggered_at": datetime.now(timezone.utc).isoformat(),
            "result":       result,
        }).execute()
    except Exception as e:
        log.warning(f"Could not record pipeline run: {e}")


# ── Signature verification ────────────────────────────────────────
def _verify_signature(body: bytes, header_value: Optional[str]) -> bool:
    secret = os.environ.get("PIPELINE_WEBHOOK_SECRET", "")
    if not secret:
        log.warning("PIPELINE_WEBHOOK_SECRET not set — skipping signature check")
        return True
    if not header_value:
        return False
    expected = "sha256=" + hmac.new(
        secret.encode(), body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, header_value)


# ── CLI mode ──────────────────────────────────────────────────────
def cli_mode() -> None:
    missing = validate_env()
    if missing:
        log.error(f"Missing required environment variables: {missing}")
        sys.exit(1)
    try:
        result = run_pipeline()
        if result.get("errors"):
            log.warning(f"Pipeline finished with errors: {result['errors']}")
            sys.exit(1)
        sys.exit(0)
    except Exception:
        log.exception("Pipeline crashed with an unhandled exception")
        sys.exit(2)


# ── Server mode ───────────────────────────────────────────────────
def server_mode() -> None:
    try:
        from fastapi import FastAPI, Request, HTTPException, Header
        import uvicorn
    except ImportError:
        log.error("Run: pip install fastapi uvicorn")
        sys.exit(1)

    missing = validate_env()
    if missing:
        log.error(f"Missing required environment variables: {missing}")
        sys.exit(1)

    app = FastAPI(title="POS Pipeline API", version="1.0.0")

    @app.api_route("/health", methods=["GET", "HEAD"])
    async def health():
        return {
            "status":    "ok",
            "service":   "pos-pipeline",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    @app.post("/run")
    async def trigger_pipeline(
        request: Request,
        x_webhook_signature: Optional[str] = Header(None),
    ):
        body = await request.body()
        if not _verify_signature(body, x_webhook_signature):
            log.warning("Rejected request with invalid webhook signature")
            raise HTTPException(status_code=401, detail="Invalid signature")

        since_date: Optional[str] = None
        debug_html: bool          = False
        force:      bool          = False

        try:
            import json as _json
            payload = _json.loads(body) if body else {}

            raw_date = payload.get("since_date")
            if raw_date:
                datetime.strptime(raw_date, "%Y-%m-%d")
                since_date = raw_date

            if payload.get("debug_html") is True:
                debug_html = True
                log.info("debug_html=true received — raw HTML will be logged for this run")

            if payload.get("force") is True:
                if not since_date:
                    raise HTTPException(
                        status_code=400,
                        detail="force=true requires since_date to be set (safety guard)"
                    )
                force = True
                log.info(f"Force mode requested — will clear processed_emails from {since_date}")

        except HTTPException:
            raise
        except (ValueError, Exception):
            raise HTTPException(status_code=400, detail="since_date must be YYYY-MM-DD format")

        log.info(f"Pipeline triggered via webhook at {datetime.now(timezone.utc).isoformat()}")

        # Run the pipeline in a background thread so we can return 202 immediately.
        # This is critical: Vercel's serverless function freezes as soon as it
        # receives a response, so if we blocked here for 30-120 seconds the Vercel
        # fetch would time out and the pipeline would never start.
        loop = asyncio.get_event_loop()

        def _run_and_log():
            try:
                run_pipeline(since_date, debug_html, force)
            except Exception:
                log.exception("Background pipeline raised an unhandled exception")

        loop.run_in_executor(None, _run_and_log)

        from fastapi.responses import JSONResponse
        return JSONResponse(
            status_code=202,
            content={
                "status":  "triggered",
                "message": "Pipeline is running in the background",
            },
        )


    # ── Retry queue endpoint ──────────────────────────────────────────────────
    # Processes all emails currently due for retry.
    # Called automatically at the start of every /run, but can also be triggered
    # directly for immediate processing (e.g. after an AI outage clears).
    #
    # curl -X POST https://joes-pos.onrender.com/retry
    @app.post("/retry")
    async def trigger_retry(request: Request):
        body = await request.body()
        if not _verify_signature(body, request.headers.get("x-webhook-signature")):
            raise HTTPException(status_code=401, detail="Invalid signature")

        from supabase import create_client as _sc
        from retry_manager import process_retry_queue as _prq

        _supabase = _sc(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_KEY"])
        settings  = {
            r["provider_name"].lower(): r
            for r in (_supabase.table("provider_settings").select("*").execute().data or [])
        }

        loop   = asyncio.get_event_loop()
        result = await loop.run_in_executor(None, lambda: _prq(_supabase, settings))
        return {"status": "ok", **result}

    # ── Moniepoint real-time webhook ──────────────────────────────────────────
    # Register https://joes-pos.onrender.com/moniepoint/webhook in your
    # Moniepoint dashboard (Settings → Notifications → Webhook URL).
    # Store your Moniepoint webhook secret as MONIEPOINT_WEBHOOK_SECRET in Render.
    @app.post("/moniepoint/webhook")
    async def moniepoint_webhook(request: Request):
        import json as _json, hashlib, hmac as _hmac

        body = await request.body()
        log.info(f"Moniepoint webhook received — {len(body)} bytes")

        # Signature verification
        mp_secret = os.environ.get("MONIEPOINT_WEBHOOK_SECRET", "")
        if mp_secret:
            sig_header = request.headers.get("x-moniepoint-signature", "")
            expected   = _hmac.new(mp_secret.encode(), body, hashlib.sha256).hexdigest()
            if not _hmac.compare_digest(sig_header, expected):
                log.warning("Moniepoint webhook: invalid signature — rejected")
                raise HTTPException(status_code=401, detail="Invalid signature")
        else:
            log.warning("MONIEPOINT_WEBHOOK_SECRET not set — skipping sig check")

        try:
            payload = _json.loads(body)
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid JSON")

        log.info(f"Moniepoint raw payload: {_json.dumps(payload)}")

        # Moniepoint wraps in a "data" key; handle both flat and nested shapes
        data = payload.get("data", payload)

        # Field mapping — covers known Moniepoint field name variants
        raw_ref    = (data.get("transactionReference") or data.get("reference")
                      or data.get("rrn") or data.get("id", ""))
        raw_amt    = float(data.get("amount") or data.get("transactionAmount") or 0)
        raw_status = (data.get("status") or data.get("responseCode") or "").upper()
        terminal   = (data.get("terminalId") or data.get("terminal_id")
                      or data.get("posTerminalId") or "")
        raw_type   = (data.get("transactionType") or data.get("type")
                      or data.get("channel") or "UNKNOWN").upper()
        raw_date   = (data.get("dateTime") or data.get("transactionDate")
                      or data.get("createdAt")
                      or datetime.now(timezone.utc).isoformat())

        status_ok = raw_status in ("SUCCESSFUL", "SUCCESS", "00", "APPROVED")

        TYPE_MAP = {
            "CARD": "WITHDRAWAL", "POS": "WITHDRAWAL",
            "CASH_WITHDRAWAL": "WITHDRAWAL", "WITHDRAWAL": "WITHDRAWAL",
            "TRANSFER": "TRANSFER", "FUND_TRANSFER": "TRANSFER",
            "DEPOSIT": "DEPOSIT", "CASH_DEPOSIT": "DEPOSIT",
            "AIRTIME": "AIRTIME", "DATA": "DATA",
            "ELECTRICITY": "ELECTRICITY", "TV": "TV",
            "BETTING": "BETTING", "BILLS": "BILLS",
        }
        tx_type = TYPE_MAP.get(raw_type, "UNKNOWN")

        try:
            tx_date = str(raw_date)[:10]
            datetime.strptime(tx_date, "%Y-%m-%d")
        except Exception:
            tx_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        # Profit calculation
        from supabase import create_client as _create_client
        _supabase = _create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_KEY"])
        settings_rows = _supabase.table("provider_settings").select("*").execute()
        settings_by_prov = {r["provider"]: r for r in (settings_rows.data or [])}
        settings = settings_by_prov.get("moniepoint") or settings_by_prov.get("")

        if settings and status_ok:
            profit_data = calculate_transaction_profit(
                amount=raw_amt, transaction_type=tx_type, settings=settings,
            )
        else:
            profit_data = {"customer_charge": 0.0, "provider_fee": 0.0,
                           "profit": 0.0, "calculation_method": "unknown"}

        row = {
            "processed_email_id":    None,
            "terminal_id":           terminal or None,
            "provider":              "moniepoint",
            "transaction_type":      tx_type,
            "direction":             "DEBIT" if tx_type in ("WITHDRAWAL", "TRANSFER") else "CREDIT",
            "amount":                raw_amt,
            "status":                "SUCCESSFUL" if status_ok else raw_status,
            "transaction_date":      tx_date,
            "transaction_reference": raw_ref or None,
            "customer_charge":       profit_data["customer_charge"],
            "provider_fee":          profit_data["provider_fee"],
            "calculation_method":    profit_data.get("calculation_method"),
            "raw_data":              payload,
        }

        result = _supabase.table("transactions").upsert(
            row,
            on_conflict="transaction_reference,transaction_date,provider",
            ignore_duplicates=True,
        ).execute()

        log.info(
            f"Moniepoint tx saved — ref={raw_ref} type={tx_type} "
            f"amount={raw_amt} status={raw_status} profit={profit_data.get('profit', 0)}"
        )
        return {"status": "ok", "reference": raw_ref, "saved": bool(result.data)}

    # ── Manual statement upload ──────────────────────────────────────────────
    # Accepts a locally-downloaded OPay PDF or Excel statement and parses it
    # directly into the transactions table — no email required.
    #
    # curl -X POST https://joes-pos.onrender.com/upload-statement \
    #   -H "x-webhook-signature: <sig>" \
    #   -F "file=@/path/to/statement.pdf"
    @app.post("/upload-statement")
    async def upload_statement(
        request: Request,
        x_webhook_signature: Optional[str] = Header(None),
    ):
        from fastapi import UploadFile, File
        import gc

        body = await request.body()
        if not _verify_signature(body or b"", x_webhook_signature):
            # For multipart, body is not the file — use a simpler secret header check
            secret = os.environ.get("PIPELINE_WEBHOOK_SECRET", "")
            if secret and x_webhook_signature != f"Bearer {secret}":
                raise HTTPException(status_code=401, detail="Invalid signature")

        form   = await request.form()
        upload = form.get("file")
        if not upload:
            raise HTTPException(status_code=400, detail="No file uploaded — use form field 'file'")

        filename   = upload.filename or "upload"
        file_bytes = await upload.read()
        ext        = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""

        from opay_statement_parser import parse_opay_pdf, parse_opay_excel
        from profit_calculator import calculate_transaction_profit
        from supabase import create_client as _sc

        _supabase = _sc(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_KEY"])

        # Parse based on file type
        if ext == "pdf":
            log.info(f"Manual upload: parsing PDF '{filename}' ({len(file_bytes)} bytes)")
            transactions = parse_opay_pdf(file_bytes)
        elif ext in ("xlsx", "xls"):
            log.info(f"Manual upload: parsing Excel '{filename}' ({len(file_bytes)} bytes)")
            transactions = parse_opay_excel(file_bytes)
        else:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported file type '.{ext}' — upload a .pdf or .xlsx statement"
            )

        # Free memory now that parsing is done
        del file_bytes
        gc.collect()

        if not transactions:
            raise HTTPException(
                status_code=422,
                detail=(
                    "Parser extracted 0 transactions. "
                    "Check that this is an OPay statement PDF or Excel file."
                )
            )

        log.info(f"Manual upload: {len(transactions)} transactions parsed from '{filename}'")

        # Fetch provider settings for profit calculation
        settings_rows    = _supabase.table("provider_settings").select("*").execute()
        settings_by_prov = {r["provider_name"].lower(): r for r in (settings_rows.data or [])}
        settings         = settings_by_prov.get("opay")

        rows_to_insert = []
        for tx in transactions:
            status = tx.get("status", "").upper()
            if status not in ("SUCCESS", "SUCCESSFUL"):
                continue

            profit_data = (
                calculate_transaction_profit(
                    amount=float(tx.get("amount", 0)),
                    transaction_type=tx.get("type", "UNKNOWN"),
                    settings=settings,
                )
                if settings else
                {"customer_charge": 0.0, "provider_fee": 0.0,
                 "profit": 0.0, "calculation_method": "unknown"}
            )

            direction_raw = tx.get("direction")
            direction = None
            if isinstance(direction_raw, str):
                d = direction_raw.strip().upper()
                if d in ("DEBIT", "CREDIT"):
                    direction = d

            rows_to_insert.append({
                "processed_email_id":    None,
                "terminal_id":           tx.get("terminal_id"),
                "provider":              "OPay",
                "transaction_type":      tx.get("type", "UNKNOWN"),
                "direction":             direction,
                "amount":                float(tx.get("amount", 0)),
                "status":                "SUCCESSFUL",
                "transaction_date":      tx.get("date"),
                "transaction_reference": tx.get("reference"),
                "customer_charge":       profit_data["customer_charge"],
                "provider_fee":          profit_data["provider_fee"],
                "calculation_method":    profit_data.get("calculation_method"),
                "raw_data":              tx,
            })

        saved = 0
        CHUNK = 500
        for i in range(0, len(rows_to_insert), CHUNK):
            chunk = rows_to_insert[i : i + CHUNK]
            _supabase.table("transactions").upsert(
                chunk,
                on_conflict="transaction_reference,transaction_date,provider",
                ignore_duplicates=True,
            ).execute()
            saved += len(chunk)

        log.info(f"Manual upload complete — {saved} rows upserted from '{filename}'")
        return {
            "status":   "ok",
            "filename": filename,
            "parsed":   len(transactions),
            "saved":    saved,
        }

    port = int(os.environ.get("PORT", 8000))
    log.info(f"Starting POS pipeline server on port {port}")
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="info")


# ── Entry point ───────────────────────────────────────────────────
if __name__ == "__main__":
    if "--serve" in sys.argv:
        server_mode()
    else:
        cli_mode()
