"""FairMoney account-statement parser.

The supplied FairMoney PDF uses a visual table whose transaction rows wrap
across two text lines.  This parser groups PDF words by their y-coordinate and
uses the statement's column positions rather than guessing from line order.
"""
from __future__ import annotations

import hashlib
import logging
import re
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

log = logging.getLogger(__name__)

_DATE_RE = re.compile(r"^\d{2}/\d{2}/\d{4}$")
_TIME_RE = re.compile(r"^\d{1,2}:\d{2}\s*(?:AM|PM)$", re.I)
_AMOUNT_RE = re.compile(r"^\(?-?\d[\d,]*(?:\.\d{1,2})?\)?$")
_HEADER_WORDS = {"date", "reference", "description", "debit", "credit", "charge", "balance"}


def _amount(value: str | None) -> float | None:
    if not value:
        return None
    value = value.strip().replace(",", "")
    if not value or value in {"-", "--"}:
        return None
    try:
        return float(Decimal(value.replace("(", "-").replace(")", "")))
    except (InvalidOperation, ValueError):
        return None


def _classify(description: str, debit: float | None, credit: float | None) -> tuple[str, str | None]:
    text = description.lower()
    if any(x in text for x in ("vat charge", "stamp duty", "sms billing charge", "service charge", "fee debit")):
        return "INTERNAL", "DEBIT"
    if "sent to " in text or text.startswith(("transfer to", "outbound transfer")):
        return "TRANSFER", "DEBIT"
    if "pos card purchase" in text:
        return "DEPOSIT", "CREDIT" if credit is not None else "DEBIT"
    if "commission payout" in text:
        return "DEPOSIT", "CREDIT"
    if "reversal" in text:
        return "REVERSAL", "CREDIT"
    if debit is not None and credit is None:
        return "UNKNOWN", "DEBIT"
    if credit is not None and debit is None:
        return "UNKNOWN", "CREDIT"
    return "UNKNOWN", None


def _fingerprint(row: dict[str, Any]) -> str:
    fields = (
        row.get("provider"), row.get("account_number"), row.get("transaction_date"),
        row.get("transaction_time"), row.get("reference"), row.get("description"),
        row.get("debit"), row.get("credit"), row.get("charge"), row.get("balance_after"),
    )
    return hashlib.sha256("|".join("" if v is None else str(v) for v in fields).encode()).hexdigest()


def parse_fairmoney_statement(file_bytes: bytes) -> list[dict[str, Any]]:
    """Parse a FairMoney PDF statement into complete normalized account movements."""
    try:
        import fitz
    except ImportError:
        log.error("pdfplumber is required to parse FairMoney statements")
        return []

    try:
        pdf = fitz.open(stream=file_bytes, filetype="pdf")
    except Exception as exc:
        log.warning("FairMoney PDF could not be opened: %s", exc)
        return []

    with pdf:
        if not pdf:
            return []
        first_text = pdf[0].get_text() or ""
        account_name_match = re.search(r"Account Name:\s*(.+)", first_text)
        account_number_match = re.search(r"Account Number:\s*(\S+)", first_text)
        account_name = account_name_match.group(1).strip() if account_name_match else None
        account_number = account_number_match.group(1).strip() if account_number_match else None
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()

        for page_number, page in enumerate(pdf, start=1):
            words = page.get_text("words") or []
            lines: dict[float, list[dict[str, Any]]] = defaultdict(list)
            for x0, y0, x1, y1, token, block_no, line_no, word_no in words:
                lines[round(float(y0), 1)].append({"x0": x0, "x1": x1, "text": token})
            ordered = []
            for top in sorted(lines):
                ordered.append((top, sorted(lines[top], key=lambda w: float(w["x0"]))))

            current = None
            for _, line_words in ordered:
                line_text = " ".join(w["text"] for w in line_words).strip()
                first_word = line_words[0]["text"] if line_words else ""
                if first_word.lower() in _HEADER_WORDS:
                    continue
                if any(marker in line_text.lower() for marker in (
                    "www.fairmoney.io", "pade odanye", "licensed by central bank",
                    "insured by the ndic",
                )):
                    if current:
                        rows.append(current)
                        current = None
                    continue
                if _DATE_RE.match(first_word):
                    if current:
                        rows.append(current)
                    current = {
                        "date_raw": first_word,
                        "reference_parts": [],
                        "description_parts": [],
                        "debit": None, "credit": None, "charge": None, "balance_after": None,
                        "time_raw": None,
                    }

                if not current:
                    continue

                time_match = re.search(r"\b(\d{1,2}:\d{2})\s*(AM|PM)\b", line_text, re.I)
                if time_match:
                    current["time_raw"] = f"{time_match.group(1)} {time_match.group(2)}"
                for word in line_words:
                    x = float(word["x0"])
                    token = word["text"]
                    if _TIME_RE.match(token) or token.upper() in {"AM", "PM"}:
                        continue
                    if x < 175 and token != current["date_raw"]:
                        if re.fullmatch(r"\d+", token):
                            current["reference_parts"].append(token)
                    elif _AMOUNT_RE.match(token):
                        # Amounts may begin slightly left of the debit column's
                        # nominal x-coordinate, so classify numeric cells by
                        # their right edge after reference fragments are handled.
                        value = _amount(token)
                        if value is None:
                            continue
                        right_edge = float(word["x1"])
                        if 340 < right_edge <= 400:
                            current["debit"] = value
                        elif 400 < right_edge <= 454:
                            current["credit"] = value
                        elif 454 < right_edge <= 516:
                            current["charge"] = value
                        elif right_edge > 516:
                            current["balance_after"] = value
                    elif 175 <= x < 340:
                        current["description_parts"].append(token)

            if current:
                rows.append(current)
                current = None

        transactions = []
        for raw in rows:
            date_raw = raw.get("date_raw")
            try:
                date_value = datetime.strptime(date_raw, "%d/%m/%Y").date().isoformat()
            except (TypeError, ValueError):
                continue
            time_value = None
            if raw.get("time_raw"):
                try:
                    time_value = datetime.strptime(raw["time_raw"].upper().replace(" ", ""), "%I:%M%p").time().isoformat()
                except ValueError:
                    pass
            description = " ".join(raw["description_parts"]).strip()
            if not description:
                continue
            debit, credit = raw["debit"], raw["credit"]
            if debit is None and credit is None:
                continue
            amount = credit if credit is not None else debit
            direction = "CREDIT" if credit is not None else "DEBIT"
            category, classified_direction = _classify(description, debit, credit)
            if classified_direction:
                direction = classified_direction
            reference = "".join(raw["reference_parts"]) or None
            row = {
                "provider": "FairMoney",
                "account_name": account_name,
                "account_number": account_number,
                "account_type": "ACCOUNT",
                "transaction_date": date_value,
                "transaction_time": time_value,
                "value_date": None,
                "reference": reference,
                "description": description,
                "debit": debit,
                "credit": credit,
                "amount": amount,
                "direction": direction,
                "charge": raw["charge"],
                "balance_after": raw["balance_after"],
                "channel": None,
                "transaction_type": category,
                "status": "SUCCESS",
                "source_page": None,
            }
            fingerprint = _fingerprint(row)
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            row["source_fingerprint"] = fingerprint
            row["raw_data"] = {"reference_parts": raw["reference_parts"], "description_parts": raw["description_parts"]}
            transactions.append(row)

        log.info("FairMoney statement parser extracted %d transactions from %d pages", len(transactions), len(pdf))
        return transactions
