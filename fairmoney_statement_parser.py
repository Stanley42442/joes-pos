"""Rule-based parser for FairMoney account statement PDFs."""
import logging
import re
from datetime import datetime
from typing import Optional

log = logging.getLogger(__name__)

_DATE_RE = re.compile(r"^\d{2}/\d{2}/\d{4}$")
_TIME_RE = re.compile(r"^\d{1,2}:\d{2}\s+[AP]M$", re.I)
_REF_RE = re.compile(r"^\d+$")
_MONEY_RE = re.compile(r"^\d[\d,]*\.\d{2}$")


def is_fairmoney_statement_pdf(file_bytes: bytes) -> bool:
    """Identify FairMoney's text-based account statement, not arbitrary PDFs."""
    try:
        import fitz
        with fitz.open(stream=file_bytes, filetype="pdf") as pdf:
            sample = "\n".join(page.get_text() for page in list(pdf)[:2]).lower()
        return "fairmoney.io" in sample and "account statement" in sample
    except Exception as exc:
        log.warning("FairMoney PDF identification failed: %s", exc)
        return False


def _classify(description: str) -> tuple[str, Optional[str]]:
    text = re.sub(r"\s+", " ", description).strip().lower()
    if any(term in text for term in (
        "stamp duty", "vat charge", "monthly sms billing", "commission payout",
        "fee debit", "account maintenance", "service charge",
    )):
        return "INTERNAL", "DEBIT"
    if "autoreversal" in text or "auto reversal" in text or "reversal" in text:
        return "REVERSAL", "CREDIT"
    if "pos card purchase" in text or "pos purchase" in text or "card purchase" in text:
        return "WITHDRAWAL", "DEBIT"
    if text.startswith("sent to ") or text.startswith("transfer to "):
        return "TRANSFER", "DEBIT"
    if text.startswith("received from ") or text.startswith("transfer from "):
        return "TRANSFER", "CREDIT"
    if "cash deposit" in text:
        return "DEPOSIT", "CREDIT"
    return "UNKNOWN", None


def _amount(raw: str) -> Optional[float]:
    try:
        return float(raw.replace(",", ""))
    except (TypeError, ValueError):
        return None


def parse_fairmoney_statement_pdf(file_bytes: bytes) -> list[dict]:
    """Parse FairMoney's Date/Reference/Description/Debit/Credit/Charge/Balance PDF."""
    try:
        import fitz
        with fitz.open(stream=file_bytes, filetype="pdf") as pdf:
            lines = [line.strip() for page in pdf for line in page.get_text().splitlines()]
    except Exception as exc:
        log.warning("FairMoney PDF text extraction failed: %s", exc)
        return []

    transactions: list[dict] = []
    seen: set[tuple] = set()
    i = 0
    while i < len(lines):
        if not _DATE_RE.match(lines[i]):
            i += 1
            continue

        date_raw = lines[i]
        i += 1
        if i >= len(lines) or not _TIME_RE.match(lines[i]):
            continue
        time_raw = lines[i]
        i += 1

        # Reference IDs wrap across two or more lines in the exported PDF.
        ref_parts = []
        while i < len(lines) and _REF_RE.match(lines[i]):
            ref_parts.append(lines[i])
            i += 1
        reference = "".join(ref_parts) or None

        # Description can wrap; the first currency-formatted line begins amounts.
        desc_parts = []
        while i < len(lines) and not _MONEY_RE.match(lines[i]):
            if _DATE_RE.match(lines[i]):
                break
            if lines[i] and "www.fairmoney.io" not in lines[i].lower():
                desc_parts.append(lines[i])
            i += 1
        description = re.sub(r"\s+", " ", " ".join(desc_parts)).strip()

        amount_lines = []
        while i < len(lines) and _MONEY_RE.match(lines[i]):
            amount_lines.append(lines[i])
            i += 1
        if not description or len(amount_lines) < 2:
            continue

        # In this statement, the first value is the transaction debit/credit,
        # an optional second value is the bank charge, and the final is balance.
        tx_amount = _amount(amount_lines[0])
        balance = _amount(amount_lines[-1])
        statement_charge = _amount(amount_lines[1]) if len(amount_lines) >= 3 else 0.0
        if tx_amount is None or balance is None:
            continue

        try:
            tx_date = datetime.strptime(date_raw, "%d/%m/%Y").strftime("%Y-%m-%d")
            tx_time = datetime.strptime(time_raw.upper(), "%I:%M %p").strftime("%H:%M:%S")
        except ValueError:
            continue

        tx_type, direction = _classify(description)
        key = (reference, tx_date, tx_time)
        if key in seen:
            continue
        seen.add(key)

        transactions.append({
            "type": tx_type,
            "direction": direction,
            "amount": tx_amount,
            "status": "SUCCESS",
            "provider": "fairmoney",
            "terminal_id": None,
            "reference": reference,
            "date": tx_date,
            "time": tx_time,
            "description": description,
            "statement_charge": statement_charge,
            "statement_balance": balance,
        })

    # Reconcile bank fee rows with the preceding customer transaction in the
    # same minute. FairMoney lists VAT and stamp duty as separate statement rows.
    for tx in transactions:
        tx["statement_provider_fee"] = float(tx.get("statement_charge") or 0.0)

    for fee_row in transactions:
        desc = fee_row.get("description", "").lower()
        if fee_row.get("type") != "INTERNAL" or not (
            "vat charge" in desc or "stamp duty" in desc
        ):
            continue
        for customer_tx in reversed(transactions):
            if (
                customer_tx is fee_row:
                    break
            if (
                customer_tx.get("date") == fee_row.get("date")
                and customer_tx.get("time") == fee_row.get("time")
                and customer_tx.get("type") not in ("INTERNAL", "UNKNOWN", "REVERSAL")
            ):
                customer_tx["statement_provider_fee"] += float(fee_row.get("amount") or 0.0)
                break

    log.info("FairMoney PDF parser: extracted %d transactions", len(transactions))
    return transactions
