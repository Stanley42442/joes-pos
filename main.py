#!/usr/bin/env python3
"""
POS Dashboard — Pipeline Runner

Two execution modes:

  CLI mode  (local testing, manual runs):
      python main.py

  Server mode (Railway deployment, called by Supabase Edge Function):
      python main.py --serve

The nightly schedule is owned by the Supabase Edge Function
(supabase/functions/pipeline-trigger/index.ts), which POSTs to
this server's /run endpoint at 11:45 PM every day.
"""

import os
import sys
import hmac
import hashlib
import logging
import asyncio
from datetime import datetime, timezone
from typing import Optional

# ── Logging ──────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
    ]
)
log = logging.getLogger("pos_pipeline")


# ── Environment validation ────────────────────────────────────────
def validate_env() -> list[str]:
    """Return a list of missing required environment variable names."""
    required = [
        "GMAIL_ADDRESS",
        "GMAIL_APP_PASSWORD",
        "SUPABASE_URL",
        "SUPABASE_SERVICE_KEY",
    ]
    ai_keys = ["GEMINI_API_KEY", "GROQ_API_KEY", "TOGETHER_API_KEY"]

    missing = [k for k in required if not os.environ.get(k)]

    if not any(os.environ.get(k) for k in ai_keys):
        missing.append("(one of GEMINI_API_KEY / GROQ_API_KEY / TOGETHER_API_KEY)")

    return missing


# ── Core pipeline ─────────────────────────────────────────────────
def run_pipeline() -> dict:
    """
    Fetch new settlement emails → extract transactions via AI →
    calculate profit → store in Supabase.

    Returns a summary dict that is forwarded as the HTTP response
    in server mode and logged in CLI mode.
    """
    from dynamic_email_retriever import retrieve_pos_emails
    from pipeline_architecture import process_email_batch

    start = datetime.now(timezone.utc)
    log.info("=" * 55)
    log.info("POS Pipeline starting")
    log.info("=" * 55)

    # ── Step 1: Fetch emails ─────────────────────────────────────
    emails = retrieve_pos_emails(user_id="default_user")
    log.info(f"Step 1 complete — {len(emails)} new settlement email(s) fetched")

    if not emails:
        log.info("No new emails. Pipeline exiting early.")
        return {
            "status": "ok",
            "emails_processed": 0,
            "transactions_saved": 0,
            "duration_seconds": 0.0,
            "message": "No new settlement emails found",
        }

    # ── Step 2: Extract + store ──────────────────────────────────
    results = process_email_batch(emails)

    duration = round((datetime.now(timezone.utc) - start).total_seconds(), 2)

    summary = {
        "status": "ok" if not results.get("errors") else "partial",
        "emails_processed": results.get("emails_processed", 0),
        "transactions_saved": results.get("transactions_saved", 0),
        "errors": results.get("errors", []),
        "ai_provider_used": results.get("ai_provider_used"),
        "duration_seconds": duration,
        "completed_at": datetime.now(timezone.utc).isoformat(),
    }

    log.info("=" * 55)
    log.info(f"Pipeline complete — {summary}")
    log.info("=" * 55)
    return summary


# ── Signature verification ────────────────────────────────────────
def _verify_signature(body: bytes, header_value: Optional[str]) -> bool:
    """
    Verify the HMAC-SHA256 signature sent by the Supabase Edge Function.
    If PIPELINE_WEBHOOK_SECRET is not set, verification is skipped
    (useful for local testing, but set the secret in production).
    """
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
    """Run the pipeline once and exit. Good for cron or manual runs."""
    missing = validate_env()
    if missing:
        log.error(f"Missing required environment variables: {missing}")
        log.error("Run: cp .envrc.example .envrc  then fill in values and direnv allow")
        sys.exit(1)

    try:
        result = run_pipeline()
        if result.get("errors"):
            log.warning(
                f"Pipeline finished with {len(result['errors'])} error(s): "
                f"{result['errors']}"
            )
            sys.exit(1)
        sys.exit(0)

    except Exception:
        log.exception("Pipeline crashed with an unhandled exception")
        sys.exit(2)


# ── Server mode ───────────────────────────────────────────────────
def server_mode() -> None:
    """
    Start a FastAPI HTTP server.
    Endpoints:
      GET  /health  →  liveness probe (Railway uses this)
      POST /run     →  trigger the pipeline (called by Supabase Edge Function)
    """
    try:
        from fastapi import FastAPI, Request, HTTPException, Header
        import uvicorn
    except ImportError:
        log.error(
            "Server mode requires additional packages.\n"
            "Run: pip install fastapi uvicorn"
        )
        sys.exit(1)

    missing = validate_env()
    if missing:
        log.error(f"Missing required environment variables: {missing}")
        sys.exit(1)

    app = FastAPI(
        title="POS Pipeline API",
        description="Nightly settlement email processing pipeline",
        version="1.0.0",
    )

    @app.api_route("/health", methods=["GET", "HEAD"])
    async def health():
        """Railway liveness probe."""
        return {
            "status": "ok",
            "service": "pos-pipeline",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    @app.post("/run")
    async def trigger_pipeline(
        request: Request,
        x_webhook_signature: Optional[str] = Header(None),
    ):
        """
        Trigger endpoint called by the Supabase Edge Function cron.
        Runs the pipeline in a thread pool so the HTTP response is
        not blocked (Railway has a 30s request timeout on free tier).
        """
        body = await request.body()

        if not _verify_signature(body, x_webhook_signature):
            log.warning("Rejected request with invalid webhook signature")
            raise HTTPException(status_code=401, detail="Invalid signature")

        log.info(f"Pipeline triggered via webhook at {datetime.now(timezone.utc).isoformat()}")

        loop = asyncio.get_event_loop()
        try:
            result = await loop.run_in_executor(None, run_pipeline)
        except Exception as exc:
            log.exception("Pipeline raised an unhandled exception during webhook trigger")
            raise HTTPException(status_code=500, detail=str(exc)) from exc

        return result

    port = int(os.environ.get("PORT", 8000))
    log.info(f"Starting POS pipeline server on port {port}")
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="info")


# ── Entry point ───────────────────────────────────────────────────
if __name__ == "__main__":
    if "--serve" in sys.argv:
        server_mode()
    else:
        cli_mode()
