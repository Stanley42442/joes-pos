"""
dynamic_email_retriever.py

Connects to Gmail via IMAP, filters emails from user-configured POS
providers, extracts body text + downloadable attachments (CSV, Excel, PDF),
and prevents duplicate processing using a two-layer check.

Requirements:
    pip install supabase beautifulsoup4 openpyxl pdfplumber httpx

Environment variables (set via direnv .envrc):
    GMAIL_ADDRESS
    GMAIL_APP_PASSWORD
    SUPABASE_URL
    SUPABASE_SERVICE_KEY
    DASHBOARD_USER_ID
"""

import csv
import datetime
import email
import email.utils
import imaplib
import io
import logging
import os
from email.header import decode_header
from typing import Optional

from bs4 import BeautifulSoup
from supabase import Client, create_client

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler("retriever.log"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration — all values from environment, never hardcoded
# ---------------------------------------------------------------------------
IMAP_SERVER = "imap.gmail.com"
IMAP_PORT   = 993

EMAIL_ADDRESS    = os.environ.get("GMAIL_ADDRESS")
APP_PASSWORD     = os.environ.get("GMAIL_APP_PASSWORD")
SUPABASE_URL     = os.environ.get("SUPABASE_URL")
SUPABASE_KEY     = os.environ.get("SUPABASE_SERVICE_KEY")

_missing = [k for k, v in {
    "GMAIL_ADDRESS": EMAIL_ADDRESS,
    "GMAIL_APP_PASSWORD": APP_PASSWORD,
    "SUPABASE_URL": SUPABASE_URL,
    "SUPABASE_SERVICE_KEY": SUPABASE_KEY,
}.items() if not v]

if _missing:
    raise EnvironmentError(
        f"Missing required environment variables: {', '.join(_missing)}\n"
        "Set them in your .envrc and run: direnv allow"
    )

supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

# ---------------------------------------------------------------------------
# Safety caps
# ---------------------------------------------------------------------------
# Applied AFTER duplicate filtering — these are limits on how many NEW
# (unprocessed) emails a single run will work through.
#
# Normal daily runs:  50  — generous buffer for a busy POS day
# Backfill runs:     500  — allows full history to be imported in batches
#
# The candidate pool fetched from IMAP is uncapped; we skip already-processed
# emails via the two-layer check before the cap is ever applied.
SAFETY_CAP_NORMAL   = 50
SAFETY_CAP_BACKFILL = 500

# ---------------------------------------------------------------------------
# Supported attachment MIME types → internal label
# ---------------------------------------------------------------------------
ATTACHMENT_MIME_MAP = {
    "text/csv":                                                       "csv",
    "application/csv":                                                "csv",
    "application/vnd.ms-excel":                                       "excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "excel",
    # OPay sends .xlsx files with this MIME type — openpyxl reads zip natively
    "application/zip":                                                "excel",
    "application/pdf":                                                "pdf",
}


# ---------------------------------------------------------------------------
# Text utilities
# ---------------------------------------------------------------------------
def clean_text(raw) -> str:
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="ignore")
    return str(raw) if raw else ""


def strip_html(html: str) -> str:
    """Convert an HTML email body to clean readable plain text."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "head"]):
        tag.decompose()
    lines = [line.strip() for line in soup.get_text(separator="\n").splitlines() if line.strip()]
    return "\n".join(lines)


def extract_sender_email(from_header: str) -> str:
    """
    Normalise a From header to a bare lowercase email address.
    Handles both 'Name <addr>' and plain 'addr' formats.
    """
    from_header = from_header or ""
    if "<" in from_header and ">" in from_header:
        return from_header.split("<")[1].split(">")[0].strip().lower()
    return from_header.strip().lower()


# ---------------------------------------------------------------------------
# Attachment parsers
# ---------------------------------------------------------------------------
def parse_csv_attachment(file_bytes: bytes) -> Optional[str]:
    """Parse a CSV file and return its content as a plain-text table."""
    try:
        content = file_bytes.decode("utf-8", errors="ignore")
        reader = csv.DictReader(io.StringIO(content))
        rows = list(reader)
        if not rows:
            return None
        headers = ",".join(rows[0].keys())
        body    = "\n".join(",".join(str(v) for v in row.values()) for row in rows)
        return f"{headers}\n{body}"
    except Exception as exc:
        log.warning(f"CSV parse failed: {exc}")
        return None


def parse_excel_attachment(file_bytes: bytes) -> Optional[str]:
    """Parse an XLSX/XLS file and return its first sheet as plain text."""
    try:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
        ws = wb.active
        lines = []
        for row in ws.iter_rows(values_only=True):
            if any(c is not None for c in row):
                lines.append(",".join("" if c is None else str(c) for c in row))
        return "\n".join(lines) if lines else None
    except ImportError:
        log.warning("openpyxl not installed — run: pip install openpyxl")
        return None
    except Exception as exc:
        log.warning(f"Excel parse failed: {exc}")
        return None


def parse_pdf_attachment(file_bytes: bytes) -> Optional[str]:
    """Extract text from a PDF attachment page by page."""
    try:
        import pdfplumber
        pages = []
        with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
            for page in pdf.pages:
                text = page.extract_text()
                if text:
                    pages.append(text)
        return "\n".join(pages) if pages else None
    except ImportError:
        log.warning("pdfplumber not installed — run: pip install pdfplumber")
        return None
    except Exception as exc:
        log.warning(f"PDF parse failed: {exc}")
        return None


def extract_attachments(msg) -> list[dict]:
    """
    Walk the MIME tree and extract all supported attachments.
    Returns a list of dicts: {filename, attachment_type, content_text}
    """
    results = []
    for part in msg.walk():
        content_type        = part.get_content_type()
        content_disposition = str(part.get("Content-Disposition", ""))
        filename            = part.get_filename()

        # Accept parts with explicit attachment/inline disposition,
        # OR parts with a filename but no disposition header (OPay sends PDFs this way).
        has_disposition = "attachment" in content_disposition or "inline" in content_disposition
        if not has_disposition and not filename:
            continue

        if content_type not in ATTACHMENT_MIME_MAP:
            log.info(f"Skipping unsupported attachment type: {content_type}")
            continue

        filename        = filename or f"attachment.{ATTACHMENT_MIME_MAP[content_type]}"
        file_bytes      = part.get_payload(decode=True)
        attachment_type = ATTACHMENT_MIME_MAP[content_type]

        if not file_bytes:
            continue

        # PDFs are NOT pre-parsed here to avoid loading pdfplumber twice:
        # - Rule-based parsers (e.g. OPay) call parse_opay_pdf() from raw_bytes directly.
        # - AI route: pipeline_architecture.py lazily extracts text if content_text is None.
        # Excel and CSV are light enough to parse eagerly.
        if attachment_type == "pdf":
            log.info(f"Deferred PDF text extraction: {filename} ({len(file_bytes)} bytes)")
            results.append({
                "filename":        filename,
                "attachment_type": "pdf",
                "content_text":    None,   # extracted lazily when needed
                "raw_bytes":       file_bytes,
            })
            continue

        parser_map = {
            "csv":   parse_csv_attachment,
            "excel": parse_excel_attachment,
        }
        content_text = parser_map[attachment_type](file_bytes)

        if content_text:
            log.info(f"Extracted {attachment_type} attachment: {filename}")
            attachment_record = {
                "filename":        filename,
                "attachment_type": attachment_type,
                "content_text":    content_text,
                # raw_bytes preserved so the OPay statement parser can re-parse
                # with full fidelity (openpyxl directly from bytes)
                "raw_bytes":       file_bytes if attachment_type == "excel" else None,
            }
            results.append(attachment_record)
        else:
            log.warning(f"Attachment extracted but yielded no parsable text: {filename}")

    return results


# ---------------------------------------------------------------------------
# Email body extraction
# ---------------------------------------------------------------------------
def extract_body(msg) -> str:
    """
    Extract the best readable body from an email.
    Priority: text/plain → text/html (stripped) → empty string.
    Skips MIME parts that are attachments.
    """
    plain_text = None
    html_text  = None

    if msg.is_multipart():
        for part in msg.walk():
            content_type        = part.get_content_type()
            content_disposition = str(part.get("Content-Disposition", ""))

            if "attachment" in content_disposition:
                continue

            payload = part.get_payload(decode=True)
            if not payload:
                continue

            if content_type == "text/plain" and plain_text is None:
                plain_text = clean_text(payload)
            elif content_type == "text/html" and html_text is None:
                html_text = strip_html(clean_text(payload))
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            if msg.get_content_type() == "text/html":
                html_text = strip_html(clean_text(payload))
            else:
                plain_text = clean_text(payload)

    return plain_text or html_text or ""


def extract_raw_html(msg) -> str:
    """
    Extract the raw (un-stripped) HTML body for debug inspection.
    Returns empty string if no HTML part is found.
    """
    if msg.is_multipart():
        for part in msg.walk():
            content_type        = part.get_content_type()
            content_disposition = str(part.get("Content-Disposition", ""))
            if "attachment" in content_disposition:
                continue
            if content_type == "text/html":
                payload = part.get_payload(decode=True)
                if payload:
                    return clean_text(payload)
    else:
        payload = msg.get_payload(decode=True)
        if payload and msg.get_content_type() == "text/html":
            return clean_text(payload)
    return ""


# ---------------------------------------------------------------------------
# IMAP search query builder
# ---------------------------------------------------------------------------
def build_imap_from_query(senders: list[str]) -> str:
    """
    Build a nested IMAP OR FROM query for multiple sender addresses.
    IMAP OR is binary, so three senders becomes: OR (FROM a) (OR (FROM b) (FROM c))
    """
    if len(senders) == 1:
        return f'FROM "{senders[0]}"'

    result = f'FROM "{senders[-1]}"'
    for sender in reversed(senders[:-1]):
        result = f'OR FROM "{sender}" {result}'
    return result


# ---------------------------------------------------------------------------
# Supabase helpers
# ---------------------------------------------------------------------------
def get_authorized_senders(user_id: str) -> list[str]:
    """
    Pull authorized sender emails from the dynamic provider registry
    (provider_configs table). Falls back to the legacy authorized_senders
    table if provider_configs is empty, for backward compatibility.
    """
    from provider_manager import get_all_authorized_senders as _from_configs
    senders = _from_configs(supabase)
    if senders:
        return senders

    # Fallback: read from legacy authorized_senders table
    log.warning(
        "provider_configs returned no senders — falling back to authorized_senders table. "
        "Run migration 005_provider_configs.sql and configure providers in Settings."
    )
    response = (
        supabase.table("authorized_senders")
        .select("sender_email")
        .execute()
    )
    if response.data:
        return [row["sender_email"].strip().lower() for row in response.data]
    return []


def is_email_processed(message_id: Optional[str], sender_email: str, email_date: str) -> bool:
    """
    Two-layer duplicate detection.

    Layer 1 — Message-ID (primary):
        Every email has a globally unique Message-ID header. Most reliable.
        Only rows with processing_status='success' count as processed.
        Stale 'pending' or 'failed' rows (left behind by a crashed extraction)
        are deleted so the email gets a fresh attempt on this run.

    Layer 2 — Sender + Date (fallback):
        Catches edge cases where Message-ID is missing or reused (some Nigerian
        bank systems send malformed emails without a proper Message-ID).
        Same status-aware logic applies.
    """
    # Layer 1
    if message_id:
        r = (
            supabase.table("processed_emails")
            .select("id, processing_status")
            .eq("message_id", message_id)
            .execute()
        )
        if r.data:
            row_status = r.data[0].get("processing_status", "pending")
            if row_status == "success":
                log.info(f"Duplicate via Message-ID: {message_id}")
                return True
            else:
                # Stale record from a previously crashed/failed extraction.
                # Delete it so this run can reprocess the email cleanly.
                log.warning(
                    f"Found stale '{row_status}' record for {message_id} — "
                    f"deleting and reprocessing."
                )
                supabase.table("processed_emails").delete().eq("message_id", message_id).execute()
                return False

    # Layer 2 — only when message_id is absent
    if not message_id and sender_email and email_date:
        r = (
            supabase.table("processed_emails")
            .select("id, processing_status")
            .eq("sender_email", sender_email)
            .eq("email_date", email_date)
            .execute()
        )
        if r.data:
            row_status = r.data[0].get("processing_status", "pending")
            if row_status == "success":
                log.warning(
                    f"Duplicate via sender+date fallback: {sender_email} | {email_date}"
                )
                return True
            else:
                log.warning(
                    f"Found stale '{row_status}' record for {sender_email} | {email_date} — "
                    f"deleting and reprocessing."
                )
                supabase.table("processed_emails").delete().eq("sender_email", sender_email).eq("email_date", email_date).execute()
                return False

    return False


class EmailAlreadyProcessed(Exception):
    def __init__(self, message_id):
        self.message_id = message_id


def mark_email_processed(message_id: Optional[str], sender_email: str,
                          email_date: str, email_time: str, user_id: str) -> None:
    """
    Record the email in processed_emails BEFORE handing content to the AI
    pipeline. If the AI crashes, we won't re-process the same email on the
    next run and risk double-counting transactions.
    """
    try:
        supabase.table("processed_emails").insert({
            "message_id":   message_id,
            "sender_email": sender_email,
            "email_date":   email_date,
            "email_time":   email_time,
            "user_id":      user_id,
            "processed_at": datetime.datetime.utcnow().isoformat(),
        }).execute()
        log.info(f"Marked processed: [{email_date} {email_time}] {sender_email}")
    except Exception as exc:
        exc_str = str(exc)
        if "23505" in exc_str or "already exists" in exc_str:
            log.info(f"Already in processed_emails (previous run) — skipping: {sender_email} | {email_date}")
            raise EmailAlreadyProcessed(message_id)
        log.error(f"CRITICAL: Could not mark email as processed. Aborting to prevent duplicate: {exc}")
        raise


# ---------------------------------------------------------------------------
# Main retrieval function
# ---------------------------------------------------------------------------
def retrieve_pos_emails(
    user_id: str,
    since_date: str | None = None,
    debug_html: bool = False,
) -> list[dict]:
    """
    Entry point for the nightly cron job and manual backfill runs.

    Args:
        user_id:    Supabase user identifier (use "default_user" for single-tenant).
        since_date: Optional ISO date string "YYYY-MM-DD". When provided the IMAP
                    search starts from that date, enabling historical backfilling.
                    Defaults to today (normal nightly behaviour).
        debug_html: When True, the raw HTML body of each email is logged at INFO
                    level so you can inspect the structure and build rule-based
                    parsers. Only enable for a single short run — the output is verbose.

    Returns a list of email dicts ready to be handed to the AI / rule-based pipeline:
    {
        message_id, subject, sender, email_date, email_time,
        email_datetime, body, attachments, has_attachments
    }

    ── CAP LOGIC ────────────────────────────────────────────────────────────────
    The safety cap is applied to UNPROCESSED emails only. All candidate email IDs
    are fetched from IMAP first; already-processed ones are skipped via the two-
    layer duplicate check; the cap limits how many new emails are worked on per
    run. This means re-running with since_date will always make forward progress,
    even when the IMAP result set is large.

        Normal daily run  → cap 50  (plenty for a busy POS day)
        Backfill run      → cap 500 (allows full history to import in batches)
    """
    log.info("Connecting to Gmail IMAP...")
    try:
        mail = imaplib.IMAP4_SSL(IMAP_SERVER, IMAP_PORT)
        mail.login(EMAIL_ADDRESS, APP_PASSWORD)
    except imaplib.IMAP4.error as exc:
        log.error(f"Gmail login failed: {exc}")
        return []

    mail.select("inbox")

    authorized_senders = get_authorized_senders(user_id)
    if not authorized_senders:
        log.warning("No authorized senders configured. Add POS provider emails in dashboard settings.")
        mail.logout()
        return []

    log.info(f"Authorized senders: {authorized_senders}")

    # Resolve the SINCE date.
    if since_date:
        try:
            parsed = datetime.datetime.strptime(since_date, "%Y-%m-%d")
            since_str = parsed.strftime("%d-%b-%Y")
        except ValueError:
            log.warning(f"Invalid since_date format '{since_date}' — falling back to today.")
            since_str = datetime.datetime.utcnow().strftime("%d-%b-%Y")
    else:
        since_str = datetime.datetime.utcnow().strftime("%d-%b-%Y")

    from_query      = build_imap_from_query(authorized_senders)
    search_criteria = f'(SINCE "{since_str}" {from_query})'
    log.info(f"IMAP search: {search_criteria}")

    status, messages = mail.search(None, search_criteria)
    if status != "OK" or not messages[0]:
        log.info("No emails from authorized POS providers in the requested date range.")
        mail.logout()
        return []

    all_email_ids   = messages[0].split()
    total_candidates = len(all_email_ids)
    safety_cap      = SAFETY_CAP_BACKFILL if since_date else SAFETY_CAP_NORMAL
    log.info(
        f"Found {total_candidates} candidate email(s). "
        f"Will skip already-processed ones, then cap new emails at {safety_cap}."
    )

    retrieved  = []
    new_count  = 0  # tracks unprocessed emails (against the cap)

    for mail_id in all_email_ids:
        # Hard stop once we've queued enough new emails for this run
        if new_count >= safety_cap:
            remaining = total_candidates - all_email_ids.index(mail_id)
            log.info(
                f"Safety cap of {safety_cap} new emails reached. "
                f"{remaining} candidate(s) remain — they will be picked up on the next run."
            )
            break

        try:
            status, full_data = mail.fetch(mail_id, "(RFC822)")
            if status != "OK":
                continue

            msg = email.message_from_bytes(full_data[0][1])

            # --- Metadata ---
            sender_raw   = msg.get("From", "")
            sender_email = extract_sender_email(sender_raw)
            message_id   = (msg.get("Message-ID") or "").strip() or None

            date_raw = msg.get("Date", "")
            try:
                parsed_dt  = email.utils.parsedate_to_datetime(date_raw)
                email_date = parsed_dt.strftime("%Y-%m-%d")
                email_time = parsed_dt.strftime("%H:%M:%S")
                email_dt   = parsed_dt.isoformat()
            except Exception:
                now        = datetime.datetime.utcnow()
                email_date = now.strftime("%Y-%m-%d")
                email_time = now.strftime("%H:%M:%S")
                email_dt   = now.isoformat()
                log.warning(f"Could not parse Date header for {message_id}; using UTC now.")

            # Final authorisation guard (IMAP OR can occasionally be loose)
            if sender_email not in authorized_senders:
                log.info(f"Skipping non-authorised sender: {sender_email}")
                continue

            # --- Two-layer duplicate check (runs for ALL candidates) ---
            if is_email_processed(message_id, sender_email, email_date):
                log.info(f"Already processed — skipping: {sender_email} | {email_date}")
                mail.store(mail_id, "+FLAGS", "\\Seen")
                continue

            # --- Decode subject ---
            raw_subject, encoding = decode_header(msg.get("Subject", "No Subject"))[0]
            if isinstance(raw_subject, bytes):
                subject = raw_subject.decode(encoding or "utf-8", errors="ignore")
            else:
                subject = raw_subject or "No Subject"

            log.info(f"New email [{new_count + 1}/{safety_cap}]: [{subject}] from {sender_email} on {email_date} {email_time}")

            # --- Debug HTML dump (one-time diagnostic, not for production) ---
            if debug_html:
                raw_html = extract_raw_html(msg)
                if raw_html:
                    log.info(
                        f"\n{'='*60}\n"
                        f"DEBUG HTML — {subject} | {sender_email} | {email_date}\n"
                        f"{'='*60}\n"
                        f"{raw_html[:8000]}"  # first 8 KB is enough to see the structure
                        f"\n{'='*60}"
                    )
                else:
                    log.info(f"DEBUG HTML — no HTML part found for: {subject}")

            # --- CRITICAL: persist the record BEFORE AI parsing ---
            try:
                mark_email_processed(message_id, sender_email, email_date, email_time, user_id)
            except EmailAlreadyProcessed:
                log.info(f"Already processed (DB race) — skipping: {sender_email} | {email_date}")
                continue

            # --- Extract content ---
            body_text   = extract_body(msg)
            attachments = extract_attachments(msg)

            if not body_text and not attachments:
                log.warning(f"Email has no parsable content: {subject}")

            retrieved.append({
                "message_id":      message_id,
                "subject":         subject,
                "sender":          sender_email,
                "email_date":      email_date,
                "email_time":      email_time,
                "email_datetime":  email_dt,
                "body":            body_text,
                "attachments":     attachments,
                "has_attachments": len(attachments) > 0,
            })

            mail.store(mail_id, "+FLAGS", "\\Seen")
            new_count += 1

        except EmailAlreadyProcessed:
            continue
        except Exception as exc:
            log.error(f"Unhandled error for email ID {mail_id}: {exc}", exc_info=True)
            continue

    mail.close()
    mail.logout()
    log.info(f"Done. {len(retrieved)} new POS email(s) ready for extraction.")
    return retrieved


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    uid = os.environ.get("DASHBOARD_USER_ID", "default_user")
    results = retrieve_pos_emails(uid)
    for r in results:
        log.info(
            f"  → {r['subject']} | {r['email_date']} {r['email_time']} "
            f"| attachments: {len(r['attachments'])}"
        )
