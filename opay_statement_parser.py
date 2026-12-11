"""
opay_statement_parser.py

Dedicated parser for OPay account statement emails.
OPay sends two statement formats depending on how the statement was requested:

  FORMAT A — Excel (.xlsx)  "Savings Account Statement"
    Subject:  Statement for OPay Account <number>
    Columns:  Trans. Date | Value Date | Description | Debit(₦) | Credit(₦) |
              Balance After(₦) | Channel | Transaction Reference
    Amounts:  split across two columns; empty cell shown as "--"

  FORMAT B — PDF  "Transaction Reports"
    Subject:  (any OPay email with a PDF attachment that has "Transaction" header)
    Columns:  Date | Transaction Type | Debit/Credit(NGN) | Transaction Reference
    Amounts:  single signed column: +N = credit, -N = debit, no-sign = credit

Both parsers return the same list[dict] schema that main.py expects, so NO
AI call is needed for OPay statement emails.
"""

import io
import logging
import re
from datetime import datetime
from typing import Optional

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Shared: transaction-type mapping
# ---------------------------------------------------------------------------
DESCRIPTION_MAP = [
    # ── OWealth internal mechanics (savings ↔ wallet cycling, NOT customer txns) ──
    # These must come BEFORE the generic transfer/withdrawal patterns so they
    # are matched first. All are marked INTERNAL so the profit calculator
    # returns zero and the pipeline can skip or store-for-audit.
    (r"owealth interest",                       "INTERNAL",    "CREDIT"),
    (r"auto-save to owealth",                   "INTERNAL",    "CREDIT"),
    (r"owealth investment",                      "INTERNAL",    "CREDIT"),
    (r"owealth withdrawal",                      "INTERNAL",    "CREDIT"),  # savings→wallet funding
    # ── Bank-imposed fees (Joe's own costs, not customer service fees) ──
    (r"electronic money transfer levy",          "INTERNAL",    "DEBIT"),
    (r"stamp duty",                              "INTERNAL",    "DEBIT"),
    (r"vat on transfer",                         "INTERNAL",    "DEBIT"),
    (r"ussd charge|outstanding ussd",            "INTERNAL",    "DEBIT"),
    (r"virtual card issuance",                   "INTERNAL",    "DEBIT"),
    (r"third.party merchant",                    "INTERNAL",    "DEBIT"),
    (r"opay card payment",                       "INTERNAL",    "DEBIT"),
    (r"reversal",                                "INTERNAL",    "CREDIT"),
    # ── Genuine customer POS service transactions ──
    (r"transfer (from|received)",                "TRANSFER",    "CREDIT"),
    (r"transfer from (opay|bank)",               "TRANSFER",    "CREDIT"),
    (r"transfer (to|sent|out)",                  "TRANSFER",    "DEBIT"),
    (r"transfer to (opay|bank)",                 "TRANSFER",    "DEBIT"),
    (r"inbound transfer",                        "TRANSFER",    "CREDIT"),
    (r"outbound transfer",                       "TRANSFER",    "DEBIT"),
    (r"airtime",                                 "AIRTIME",     "DEBIT"),
    (r"mobiledata|mobile data|data bundle",      "DATA",        "DEBIT"),
    (r"electricity|nepa|phcn|ikedc|ekedc",       "ELECTRICITY", "DEBIT"),
    (r"dstv|gotv|startimes|cable tv",            "TV",          "DEBIT"),
    (r"bet9ja|sportybet|1xbet|betting",          "BETTING",     "DEBIT"),
]


def _classify(description: str) -> tuple[str, Optional[str]]:
    """Return (category, direction) for a description string."""
    desc_lower = description.lower().strip()
    for pattern, category, direction in DESCRIPTION_MAP:
        if re.search(pattern, desc_lower):
            return category, direction
    return "UNKNOWN", None


# ---------------------------------------------------------------------------
# Routing helper
# ---------------------------------------------------------------------------
def is_opay_statement_email(sender_email: str, subject: str) -> bool:
    """
    True if this email is an OPay account statement and should bypass AI.
    Matches both the Excel statement and the PDF transaction report.
    """
    sender_lower  = (sender_email or "").lower()
    subject_lower = (subject or "").lower()
    return "opay" in sender_lower and (
        "statement" in subject_lower
        or "transaction report" in subject_lower
    )


def has_opay_statement_attachment(attachments: list[dict]) -> bool:
    """True if any attachment is Excel or PDF (statement formats)."""
    return any(
        a.get("attachment_type") in ("excel", "pdf")
        for a in attachments
    )


# ===========================================================================
# FORMAT A — Excel parser
# ===========================================================================
def _parse_amount_excel(raw) -> Optional[float]:
    """Handle '--', '₦1,234.56', None."""
    if raw is None or str(raw).strip() in ("--", "-", ""):
        return None
    cleaned = re.sub(r"[₦,\s]", "", str(raw))
    try:
        return float(cleaned)
    except ValueError:
        return None


def _parse_date_excel(raw) -> tuple[Optional[str], Optional[str]]:
    """'DD Mon YYYY HH:MM:SS' → ('YYYY-MM-DD', 'HH:MM:SS')."""
    if not raw:
        return None, None
    raw_str = str(raw).strip()
    for fmt in ("%d %b %Y %H:%M:%S", "%d %b %Y"):
        try:
            dt = datetime.strptime(raw_str, fmt)
            return dt.strftime("%Y-%m-%d"), (dt.strftime("%H:%M:%S") if "%H" in fmt else None)
        except ValueError:
            continue
    return None, None


def parse_opay_excel(file_bytes: bytes) -> list[dict]:
    """
    Parse an OPay Savings Account Statement (.xlsx).
    Returns list of transaction dicts or [] on failure.
    """
    try:
        import openpyxl
    except ImportError:
        log.error("openpyxl not installed — run: pip install openpyxl")
        return []

    try:
        wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
    except Exception as exc:
        log.warning(f"OPay Excel: failed to open workbook: {exc}")
        return []

    def _parse_sheet(ws) -> list[dict]:
        """Parse one worksheet and return transactions found in it."""
        all_rows = list(ws.iter_rows(values_only=True))

        # Locate header row
        header_row_idx = None
        for i, row in enumerate(all_rows):
            row_str = " ".join(str(c) for c in row if c is not None).lower()
            if "trans. date" in row_str or "transaction date" in row_str:
                header_row_idx = i
                break

        if header_row_idx is None:
            return []  # sheet has no recognisable header — skip silently

        headers = [str(c).strip().lower() if c else "" for c in all_rows[header_row_idx]]
        col = {h: i for i, h in enumerate(headers)}

        def get_col(*names):
            for name in names:
                if name in col:
                    return col[name]
            return None

        idx_date   = get_col("trans. date", "transaction date", "trans date")
        idx_desc   = get_col("description", "narration", "transaction description")
        idx_debit  = get_col("debit(₦)", "debit", "debit(ngn)", "debit amount")
        idx_credit = get_col("credit(₦)", "credit", "credit(ngn)", "credit amount")
        idx_ref    = get_col("transaction reference", "reference", "txn ref", "txn id")
        idx_value_date = get_col("value date")
        idx_balance = get_col("balance after(₦)", "balance after", "balance")
        idx_channel = get_col("channel")

        if None in (idx_date, idx_desc):
            return []

        account_name = None
        account_number = None
        for metadata_row in all_rows[:header_row_idx]:
            for index, cell in enumerate(metadata_row):
                label = str(cell or "").strip().lower()
                if label == "account name" and index + 1 < len(metadata_row):
                    account_name = str(metadata_row[index + 1] or "").strip() or None
                elif label == "account number" and index + 1 < len(metadata_row):
                    account_number = str(metadata_row[index + 1] or "").strip() or None

        rows_out = []
        for row in all_rows[header_row_idx + 1:]:
            if all(c is None or str(c).strip() == "" for c in row):
                continue

            description = str(row[idx_desc]).strip() if row[idx_desc] else ""
            if not description:
                continue

            date_str, time_str = _parse_date_excel(row[idx_date] if idx_date is not None else None)
            debit_val   = _parse_amount_excel(row[idx_debit]  if idx_debit  is not None else None)
            credit_val  = _parse_amount_excel(row[idx_credit] if idx_credit is not None else None)
            reference   = str(row[idx_ref]).strip() if (idx_ref is not None and row[idx_ref]) else None
            value_date, _ = _parse_date_excel(row[idx_value_date] if idx_value_date is not None else None)
            balance_after = _parse_amount_excel(row[idx_balance] if idx_balance is not None else None)
            channel = str(row[idx_channel]).strip() if idx_channel is not None and row[idx_channel] else None

            if credit_val is not None and debit_val is None:
                amount, direction = credit_val, "CREDIT"
            elif debit_val is not None and credit_val is None:
                amount, direction = debit_val, "DEBIT"
            elif debit_val is not None and credit_val is not None:
                amount    = max(debit_val, credit_val)
                direction = "DEBIT" if debit_val >= credit_val else "CREDIT"
            else:
                continue

            category, desc_direction = _classify(description)
            if desc_direction == "CREDIT" and category == "DEPOSIT":
                direction = "CREDIT"

            account_type = "SAVINGS" if "saving" in ws.title.lower() else "WALLET"
            rows_out.append({
                "type":           category,
                "direction":      direction,
                "amount":         amount,
                "debit":          debit_val,
                "credit":         credit_val,
                "charge":         None,
                "balance_after":  balance_after,
                "channel":        channel,
                "account_type":   account_type,
                "account_name":   account_name,
                "account_number": account_number,
                "value_date":     value_date,
                "status":         "SUCCESS",
                "provider":       "OPay",
                "terminal_id":    None,
                "reference":      reference,
                "date":           date_str,
                "time":           time_str,
                "description":    description,
            })
        return rows_out

    # Parse every sheet and combine — the workbook has a "Wallet Account
    # Transactions" sheet and a "Savings Account Transactions" sheet.
    # Previously wb.active only read one of them.
    transactions: list[dict] = []
    seen_refs: set = set()
    for sheet_name in wb.sheetnames:
        sheet_txns = _parse_sheet(wb[sheet_name])
        for tx in sheet_txns:
            # Account is part of identity: wallet and savings can legitimately
            # contain the same reference/date for the two sides of a movement.
            dedup_key = (tx.get("account_type"), tx.get("reference"), tx.get("date"), tx.get("time"))
            if dedup_key in seen_refs:
                continue
            seen_refs.add(dedup_key)
            transactions.append(tx)
        log.info(f"OPay Excel: sheet '{sheet_name}' → {len(sheet_txns)} rows")

    log.info(f"OPay Excel parser: extracted {len(transactions)} transactions (all sheets)")
    return transactions


# ===========================================================================
# FORMAT A (PDF) — Account Statement parser
# ===========================================================================
# OPay sends the Wallet/Savings Account Statement as a PDF with one field per
# line in this order per transaction:
#   1. DD Mon YYYY HH:MM:SS          ← Trans. Time
#   2. DD Mon YYYY                   ← Value Date
#   3..N. <description lines>        ← multi-line until "--" or amount
#   N+1. "--" or X,XXX.XX            ← Debit(₦)
#   N+2. "--" or X,XXX.XX            ← Credit(₦)
#   N+3. X,XXX.XX                    ← Balance After(₦)
#   N+4. Mobile | USSD | WEB | ATM   ← Channel
#   N+5..N+6. <reference parts>      ← Transaction Reference (can wrap)
#
# Subject: "Statement for OPay Account <number>"

_STMT_TRANS_TIME_RE = re.compile(r"^\d{2} \w{3} \d{4} \d{2}:\d{2}:\d{2}$")
_STMT_VALUE_DATE_RE = re.compile(r"^\d{2} \w{3} \d{4}$")
_STMT_AMOUNT_RE     = re.compile(r"^\d[\d,]*\.\d{2}$")
_STMT_DASH          = "--"


def _parse_amount_stmt(raw: str) -> Optional[float]:
    """'1,234.56' or '--' → float or None."""
    if not raw or raw.strip() in (_STMT_DASH, "-", ""):
        return None
    try:
        return float(re.sub(r"[₦,\s]", "", raw))
    except ValueError:
        return None



def _parse_opay_value_date(raw: str) -> Optional[str]:
    try:
        return datetime.strptime(raw.strip(), "%d %b %Y").strftime("%Y-%m-%d")
    except ValueError:
        return None

def parse_opay_account_statement_pdf(file_bytes: bytes) -> list[dict]:
    """
    Parse an OPay Account Statement PDF (Wallet or Savings account).
    This is FORMAT A in PDF form — same column layout as the Excel statement
    but exported as a multi-page PDF with one field per line.

    Returns list of transaction dicts, or [] on failure.
    """
    try:
        import fitz  # pymupdf
    except ImportError:
        log.warning("pymupdf not installed — run: pip install pymupdf")
        return []

    try:
        pages_text = []
        with fitz.open(stream=file_bytes, filetype="pdf") as pdf:
            for page in pdf:
                pages_text.append(page.get_text())
        raw_text = "\n".join(pages_text)
        raw_lines = raw_text.split("\n")
        account_name_match = re.search(r"Account Name:\s*(.+)", raw_text, re.I)
        account_number_match = re.search(r"Account Number:\s*(\S+)", raw_text, re.I)
        account_type_match = re.search(r"Account Type:\s*(.+)", raw_text, re.I)
        account_name = account_name_match.group(1).strip() if account_name_match else None
        account_number = account_number_match.group(1).strip() if account_number_match else None
        account_type_text = account_type_match.group(1).strip().lower() if account_type_match else ""
        account_type = "SAVINGS" if "saving" in account_type_text else "WALLET" if "wallet" in account_type_text else "ACCOUNT"
    except Exception as exc:
        log.warning(f"OPay Account Statement PDF: failed to extract text: {exc}")
        return []

    lines = [l.strip() for l in raw_lines]
    transactions: list[dict] = []
    seen_refs: set = set()
    i = 0

    while i < len(lines):
        # ── Wait for a transaction timestamp ──────────────────────────────
        if not _STMT_TRANS_TIME_RE.match(lines[i]):
            i += 1
            continue

        trans_time_str = lines[i]
        i += 1

        # ── Value Date ────────────────────────────────────────────────────
        if i >= len(lines) or not _STMT_VALUE_DATE_RE.match(lines[i]):
            continue
        value_date_raw = lines[i]
        i += 1

        # ── Description (multi-line) ──────────────────────────────────────
        desc_lines: list[str] = []
        while i < len(lines):
            l = lines[i]
            if l == _STMT_DASH or _STMT_AMOUNT_RE.match(l):
                break
            if _STMT_TRANS_TIME_RE.match(l):
                break          # malformed / missing amount fields — abandon
            if l:
                desc_lines.append(l)
            i += 1

        description = " ".join(desc_lines).strip()
        if not description:
            continue

        # ── Debit / Credit / Balance / Channel ───────────────────────────
        if i >= len(lines):
            break
        debit_raw = lines[i]; i += 1

        if i >= len(lines):
            break
        credit_raw = lines[i]; i += 1

        if i >= len(lines):
            break
        balance_raw = lines[i]; i += 1
        balance_after = _parse_amount_stmt(balance_raw)

        if i >= len(lines):
            break
        channel = lines[i]; i += 1

        # ── Reference (may span 1-3 lines) ───────────────────────────────
        # Stop on: next timestamp, value-date-only line (footer dates),
        # blank lines, or anything that looks like a section header.
        ref_parts: list[str] = []
        while i < len(lines):
            l = lines[i]
            if (not l
                    or _STMT_TRANS_TIME_RE.match(l)
                    or _STMT_VALUE_DATE_RE.match(l)
                    or _STMT_AMOUNT_RE.match(l)):
                break
            ref_parts.append(l)
            i += 1
        reference = "".join(ref_parts).strip() or None

        # ── Amounts → direction ───────────────────────────────────────────
        debit  = _parse_amount_stmt(debit_raw)
        credit = _parse_amount_stmt(credit_raw)

        if credit is not None and debit is None:
            amount, direction = credit, "CREDIT"
        elif debit is not None and credit is None:
            amount, direction = debit, "DEBIT"
        elif debit is not None and credit is not None:
            amount    = max(debit, credit)
            direction = "DEBIT" if debit >= credit else "CREDIT"
        else:
            continue  # both blank — skip (header / footer row)

        # ── Parse timestamp ───────────────────────────────────────────────
        try:
            dt       = datetime.strptime(trans_time_str, "%d %b %Y %H:%M:%S")
            date_str = dt.strftime("%Y-%m-%d")
            time_str = dt.strftime("%H:%M:%S")
        except ValueError:
            date_str = time_str = None

        # ── Classify ──────────────────────────────────────────────────────
        category, desc_dir = _classify(description)
        # Honour description-based direction only for clear deposit patterns
        # (OWealth Interest Earned etc.); trust the column for transfers.
        if desc_dir == "CREDIT" and category == "DEPOSIT":
            direction = "CREDIT"

        # ── Deduplication within this PDF ─────────────────────────────────
        dedup_key = (reference, date_str, time_str)
        if dedup_key in seen_refs:
            continue
        seen_refs.add(dedup_key)

        transactions.append({
            "type":        category,
            "direction":   direction,
            "amount":      amount,
            "status":      "SUCCESS",
            "provider":    "OPay",
            "account_name": account_name,
            "account_number": account_number,
            "account_type": account_type,
            "value_date": _parse_date_pdf(value_date_raw.replace(" ", "-")) if False else _parse_opay_value_date(value_date_raw),
            "debit": debit,
            "credit": credit,
            "charge": None,
            "balance_after": balance_after,
            "channel": channel,
            "terminal_id": None,
            "reference":   reference,
            "date":        date_str,
            "time":        time_str,
            "description": description,
        })

    log.info(f"OPay Account Statement PDF parser: extracted {len(transactions)} transactions")
    return transactions


# ===========================================================================
# FORMAT B — PDF parser
# ===========================================================================
# Line format: DD-MM-YYYY  Description  [+|-]Amount  Reference
# Amount sign: + or no prefix = CREDIT, - = DEBIT
# Exception: "Owealth Investment" has no sign and is always CREDIT (auto-save)

_PDF_TX_RE = re.compile(
    r"^(\d{2}-\d{2}-\d{4})\s+"   # date  DD-MM-YYYY
    r"(.+?)\s+"                   # description (non-greedy)
    r"([+\-]?\d[\d,]*\.?\d*)\s+" # amount (optional sign, digits)
    r"(\S+)$"                     # reference (no spaces)
)


def _parse_date_pdf(raw: str) -> Optional[str]:
    """'DD-MM-YYYY' → 'YYYY-MM-DD'."""
    try:
        return datetime.strptime(raw.strip(), "%d-%m-%Y").strftime("%Y-%m-%d")
    except ValueError:
        return None


def _parse_amount_pdf(raw: str) -> tuple[float, str]:
    """
    Returns (amount_float, direction).
    '+' or no sign → CREDIT; '-' → DEBIT.
    """
    raw = raw.strip()
    if raw.startswith("-"):
        direction = "DEBIT"
        raw = raw[1:]
    elif raw.startswith("+"):
        direction = "CREDIT"
        raw = raw[1:]
    else:
        direction = "CREDIT"   # unsigned = credit in PDF format

    amount = float(re.sub(r",", "", raw))
    return amount, direction


def parse_opay_pdf(file_bytes: bytes, return_text: bool = False):
    """
    Parse an OPay Transaction Reports PDF.

    Args:
        file_bytes:  Raw PDF bytes.
        return_text: When True, returns (transactions, full_text) so callers
                     can cache the extracted text and avoid double pdfplumber loads.
                     When False (default), returns just the transactions list.
    """
    def _fail(text=""):
        return ([], text) if return_text else []

    try:
        import fitz  # pymupdf
    except ImportError:
        log.error("pymupdf not installed — run: pip install pymupdf")
        return _fail()

    try:
        pages_text = []
        with fitz.open(stream=file_bytes, filetype="pdf") as pdf:
            for page in pdf:
                text = page.get_text()
                if text:
                    pages_text.append(text)
        full_text = "\n".join(pages_text)
    except Exception as exc:
        log.warning(f"OPay PDF: failed to extract text: {exc}")
        return _fail()

    transactions = []
    for line in full_text.split("\n"):
        line = line.strip()
        m = _PDF_TX_RE.match(line)
        if not m:
            continue

        raw_date, description, raw_amount, reference = m.groups()

        # Skip the date-range header line (e.g. "01-04-2026/10-07-2026")
        if "/" in raw_date:
            continue

        date_str    = _parse_date_pdf(raw_date)
        amount, direction = _parse_amount_pdf(raw_amount)
        category, desc_direction = _classify(description)

        # For "Owealth Investment" (unsigned) the sign parser defaults to CREDIT,
        # which is correct — it's money moving INTO OWealth savings.
        # Override only when description strongly contradicts column direction.
        if desc_direction is not None:
            direction = desc_direction

        transactions.append({
            "type":        category,
            "direction":   direction,
            "amount":      amount,
            "status":      "SUCCESS",
            "provider":    "OPay",
            "terminal_id": None,
            "reference":   reference,
            "date":        date_str,
            "time":        None,    # PDF format has no time column
            "description": description,
        })

    log.info(f"OPay PDF parser: extracted {len(transactions)} transactions")
    return (transactions, full_text) if return_text else transactions


# ===========================================================================
# Unified entry point called by main.py
# ===========================================================================
def parse_opay_statement(attachments: list[dict]) -> list[dict]:
    """
    Try Excel first, then PDF.
    Returns the transactions from the first attachment that yields results.
    """
    # Excel preferred (more precise — has timestamps and split debit/credit)
    for att in attachments:
        if att.get("attachment_type") == "excel":
            raw = att.get("raw_bytes")
            if raw:
                txns = parse_opay_excel(raw)
                if txns:
                    return txns
                log.warning("OPay Excel parser returned 0 transactions — trying PDF")

    # PDF: try Account Statement format first (Format A PDF — multi-column, one field per line)
    # then fall back to Transaction Reports format (Format B — single-line regex)
    for att in attachments:
        if att.get("attachment_type") == "pdf":
            raw = att.get("raw_bytes")
            if not raw:
                continue

            # ── Format A PDF (Account Statement: DD Mon YYYY HH:MM:SS rows) ──
            txns = parse_opay_account_statement_pdf(raw)
            if txns:
                return txns
            log.warning("OPay Account Statement PDF parser returned 0 transactions — trying Format B")

            # ── Format B PDF (Transaction Reports: DD-MM-YYYY single-line) ──
            txns, extracted_text = parse_opay_pdf(raw, return_text=True)
            # Cache extracted text so AI fallback doesn't re-load pdfplumber
            if extracted_text and not att.get("content_text"):
                att["content_text"] = extracted_text
            if txns:
                return txns
            log.warning("OPay PDF parser (Format B) returned 0 transactions")

    log.warning("parse_opay_statement: no usable attachment found")
    return []
