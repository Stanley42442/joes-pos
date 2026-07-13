"""
alert_manager.py

Sends alerts when the pipeline encounters failures that need attention.

Uses the existing Gmail credentials — no new setup required.
Optionally sends WhatsApp messages via Twilio if TWILIO_* env vars are set.

Alerts are rate-limited per type so you don't get spammed during
a prolonged outage (configurable via ALERT_COOLDOWN_MINUTES).

Required env vars (already set):
    GMAIL_ADDRESS
    GMAIL_APP_PASSWORD

Optional env vars:
    ALERT_EMAIL              — who to alert (defaults to GMAIL_ADDRESS)
    ALERT_COOLDOWN_MINUTES   — min gap between same alert type (default 60)
    TWILIO_ACCOUNT_SID       — for WhatsApp alerts
    TWILIO_AUTH_TOKEN
    TWILIO_WHATSAPP_FROM     — e.g. whatsapp:+14155238886 (Twilio sandbox)
    ALERT_WHATSAPP_NUMBER    — e.g. whatsapp:+2348012345678 (your number)
"""

import os
import smtplib
import logging
from datetime import datetime, timezone, timedelta
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from enum import Enum
from typing import Optional

log = logging.getLogger("pos_pipeline")

# ── Config ────────────────────────────────────────────────────────

GMAIL_ADDRESS    = os.environ.get("GMAIL_ADDRESS", "")
GMAIL_PASSWORD   = os.environ.get("GMAIL_APP_PASSWORD", "")
ALERT_EMAIL      = os.environ.get("ALERT_EMAIL", GMAIL_ADDRESS)
COOLDOWN_MINUTES = int(os.environ.get("ALERT_COOLDOWN_MINUTES", "60"))

# ── Alert types ───────────────────────────────────────────────────

class AlertType(str, Enum):
    AI_ALL_FAILED        = "ai_all_failed"        # all 3 AI providers failed
    PIPELINE_CRASH       = "pipeline_crash"        # unhandled exception in pipeline
    FORMAT_CHANGE        = "format_change"         # rule-based parser returned 0
    RETRY_EXHAUSTED      = "retry_exhausted"       # email failed all retry attempts
    RETRY_QUEUE_BACKLOG  = "retry_queue_backlog"   # too many items piling up
    RETRY_RESOLVED       = "retry_resolved"        # previously failed email now OK


# ── In-memory rate limiter ────────────────────────────────────────
# Resets when the Render dyno restarts, which is fine — cooldown is
# just to prevent spam during a sustained outage, not a hard quota.

_last_sent: dict[str, datetime] = {}


def _is_cooling_down(alert_key: str) -> bool:
    last = _last_sent.get(alert_key)
    if not last:
        return False
    return (datetime.now(timezone.utc) - last).total_seconds() < COOLDOWN_MINUTES * 60


def _mark_sent(alert_key: str) -> None:
    _last_sent[alert_key] = datetime.now(timezone.utc)


# ── Email delivery ────────────────────────────────────────────────

def _send_email(subject: str, body: str) -> bool:
    if not GMAIL_ADDRESS or not GMAIL_PASSWORD:
        log.warning("[alert] Gmail credentials not set — cannot send alert email")
        return False
    if not ALERT_EMAIL:
        log.warning("[alert] ALERT_EMAIL not set — skipping email alert")
        return False

    try:
        msg               = MIMEMultipart("alternative")
        msg["From"]       = GMAIL_ADDRESS
        msg["To"]         = ALERT_EMAIL
        msg["Subject"]    = f"[JOE'S POS ALERT] {subject}"

        msg.attach(MIMEText(body, "plain"))

        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=10) as server:
            server.login(GMAIL_ADDRESS, GMAIL_PASSWORD)
            server.send_message(msg)

        log.info(f"[alert] Email sent to {ALERT_EMAIL}: {subject}")
        return True

    except smtplib.SMTPAuthenticationError:
        log.error("[alert] Gmail authentication failed — check GMAIL_APP_PASSWORD")
        return False
    except Exception as exc:
        log.warning(f"[alert] Email send failed: {exc}")
        return False


# ── WhatsApp delivery (optional) ──────────────────────────────────

def _send_whatsapp(message: str) -> bool:
    sid   = os.environ.get("TWILIO_ACCOUNT_SID")
    token = os.environ.get("TWILIO_AUTH_TOKEN")
    from_ = os.environ.get("TWILIO_WHATSAPP_FROM")
    to_   = os.environ.get("ALERT_WHATSAPP_NUMBER")

    if not all([sid, token, from_, to_]):
        return False  # Twilio not configured — silently skip

    try:
        from twilio.rest import Client
        client = Client(sid, token)
        client.messages.create(
            body=f"[JOE'S POS]\n{message}",
            from_=from_,
            to=to_,
        )
        log.info("[alert] WhatsApp message sent")
        return True

    except ImportError:
        log.warning("[alert] twilio not installed — WhatsApp alerts disabled. "
                    "Run: pip install twilio")
        return False
    except Exception as exc:
        log.warning(f"[alert] WhatsApp send failed: {exc}")
        return False


# ── Public interface ──────────────────────────────────────────────

def send_alert(
    alert_type: AlertType,
    title: str,
    detail: str,
    context: Optional[dict] = None,
    force: bool = False,
) -> None:
    """
    Send an alert via email (+ optionally WhatsApp).

    Args:
        alert_type: Used for rate-limiting — same type won't fire again
                    within ALERT_COOLDOWN_MINUTES (default 60 min).
        title:      Short one-line description shown in subject/notification.
        detail:     Full explanation of what happened.
        context:    Optional dict of key-value pairs appended to the body.
        force:      Bypass rate limiting (use for critical one-time alerts).

    Never raises — alert failures must never crash the pipeline.
    """
    alert_key = str(alert_type)

    if not force and _is_cooling_down(alert_key):
        log.info(f"[alert] Suppressed (cooldown active for {COOLDOWN_MINUTES}min): {alert_type}")
        return

    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    # Build the email body
    lines = [
        f"Time:   {now_str}",
        f"Alert:  {title}",
        "",
        detail,
    ]

    if context:
        lines += ["", "Context:"]
        lines += [f"  {k}: {v}" for k, v in context.items()]

    lines += [
        "",
        "─" * 40,
        "This is an automated alert from JOE'S POS Pipeline.",
        f"To reduce alert frequency, set ALERT_COOLDOWN_MINUTES in Render env vars.",
        f"Current cooldown: {COOLDOWN_MINUTES} minutes.",
    ]

    body      = "\n".join(lines)
    short_msg = f"{title}\n{detail}"

    _send_email(title, body)
    _send_whatsapp(short_msg)
    _mark_sent(alert_key)
