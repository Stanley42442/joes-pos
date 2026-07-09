#!/usr/bin/env python3
"""
test_with_excel.py

Test the AI extraction pipeline against a local Excel statement file
without needing a real settlement email.

Usage (from inside the JOE'S POS directory):
    python3 test_with_excel.py /path/to/your/statement.xlsx opay
"""

import io
import json
import logging
import sys
import os
import uuid
from datetime import date

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger(__name__)


def parse_excel(path: str) -> str:
    import openpyxl
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb.active
    lines = []
    for row in ws.iter_rows(values_only=True):
        if any(c is not None for c in row):
            lines.append(",".join("" if c is None else str(c) for c in row))
    return "\n".join(lines)


def main():
    if len(sys.argv) < 2:
        print("Usage: python3 test_with_excel.py <path-to-excel> [provider]")
        print("Example: python3 test_with_excel.py opay_settlement_mock.xlsx opay")
        sys.exit(1)

    excel_path = sys.argv[1]
    provider   = sys.argv[2] if len(sys.argv) > 2 else "opay"

    if not os.path.exists(excel_path):
        log.error(f"File not found: {excel_path}")
        sys.exit(1)

    # ── Step 1: Parse the Excel file ────────────────────────────
    log.info(f"Parsing Excel file: {excel_path}")
    try:
        content_text = parse_excel(excel_path)
    except ImportError:
        log.error("openpyxl not installed. Run: pip install openpyxl --break-system-packages")
        sys.exit(1)
    except Exception as e:
        log.error(f"Failed to parse Excel: {e}")
        sys.exit(1)

    log.info(f"Excel parsed — {len(content_text.splitlines())} rows extracted")
    log.info("First 5 rows preview:")
    for line in content_text.splitlines()[:5]:
        log.info(f"  {line}")

    # ── Step 2: Build a fake email dict ─────────────────────────
    # Use a unique message_id every run to avoid duplicate key errors
    unique_id = f"test-local-{uuid.uuid4().hex[:8]}"
    fake_email = {
        "message_id":      unique_id,
        "subject":         f"{provider.title()} Statement Test",
        "sender":          f"test@{provider}.com",
        "email_date":      date.today().isoformat(),
        "email_time":      "00:00:00",
        "email_datetime":  date.today().isoformat(),
        "body":            "",
        "has_attachments": True,
        "attachments": [
            {
                "filename":        os.path.basename(excel_path),
                "attachment_type": "excel",
                "content_text":    content_text,
            }
        ],
    }

    # ── Step 3: Run AI extraction ────────────────────────────────
    log.info("Running AI extraction waterfall...")
    from pipeline_architecture import extract_pos_data_with_fallback
    from ai_extraction_prompt import POS_EXTRACTION_PROMPT

    result = extract_pos_data_with_fallback(fake_email, POS_EXTRACTION_PROMPT)

    if result is None:
        log.error("All AI providers failed. Check your API keys in .envrc.")
        sys.exit(1)

    transactions = result.get("transactions", [])
    log.info(f"\n{'='*55}")
    log.info(f"Extraction complete — {len(transactions)} transaction(s) found")
    log.info(f"AI provider used: {result.get('_meta', {}).get('extracted_by', 'unknown')}")
    log.info(f"{'='*55}\n")

    if not transactions:
        log.warning("No transactions extracted. The AI may not have recognised the format.")
        sys.exit(0)

    # ── Step 4: Print extracted transactions ─────────────────────
    for i, tx in enumerate(transactions, 1):
        log.info(
            f"[{i:03d}] {tx.get('type','?'):12s} | "
            f"₦{float(tx.get('amount', 0)):>12,.2f} | "
            f"{tx.get('status','?'):8s} | "
            f"ref: {tx.get('reference') or 'N/A'} | "
            f"terminal: {tx.get('terminal_id') or 'N/A'}"
        )

    # ── Step 5: Ask whether to save to Supabase ──────────────────
    print(f"\n{'='*55}")
    print(f"Save these {len(transactions)} transaction(s) to Supabase? [y/N] ", end="")
    answer = input().strip().lower()

    if answer != "y":
        log.info("Skipped save. Re-run and answer 'y' when ready.")
        sys.exit(0)

    # ── Step 6: Save to Supabase ─────────────────────────────────
    from supabase import create_client
    from profit_calculator import calculate_transaction_profit

    supabase = create_client(
        os.environ["SUPABASE_URL"],
        os.environ["SUPABASE_SERVICE_KEY"],
    )

    # Insert processed_emails row
    email_row = supabase.table("processed_emails").insert({
        "message_id":        fake_email["message_id"],
        "sender_email":      fake_email["sender"],
        "email_date":        fake_email["email_date"],
        "email_time":        fake_email["email_time"],
        "provider":          provider,
        "subject":           fake_email["subject"],
        "has_attachments":   True,
        "transaction_count": len(transactions),
        "processing_status": "success",
        "ai_provider_used":  result.get("_meta", {}).get("extracted_by"),
    }).execute()

    processed_email_id = email_row.data[0]["id"]
    log.info(f"Created processed_emails row: {processed_email_id}")

    # Fetch provider settings for profit calculation
    settings_row = supabase.table("provider_settings") \
        .select("*").eq("provider_name", provider).maybe_single().execute()

    if not settings_row.data:
        log.error(
            f"No provider_settings row found for '{provider}'. "
            "Add one in Supabase → Table Editor → provider_settings."
        )
        sys.exit(1)

    settings = settings_row.data
    saved = 0
    skipped = 0

    for tx in transactions:
        status = tx.get("status", "").upper()
        if status not in ("SUCCESS", "SUCCESSFUL"):
            skipped += 1
            continue

        # Correct argument order and keyword names
        profit_data = calculate_transaction_profit(
            amount=float(tx.get("amount", 0)),
            transaction_type=tx.get("type", "UNKNOWN"),
            settings=settings,
        )

        supabase.table("transactions").insert({
            "processed_email_id":    processed_email_id,
            "terminal_id":           tx.get("terminal_id"),
            "provider":              provider,
            "transaction_type":      tx.get("type", "UNKNOWN"),
            "amount":                float(tx.get("amount", 0)),
            "status":                "SUCCESSFUL",
            "transaction_date":      tx.get("date") or fake_email["email_date"],
            "transaction_reference": tx.get("reference"),
            "customer_charge":       profit_data["customer_charge"],
            "provider_fee":          profit_data["provider_fee"],
            "profit":                profit_data["profit"],
            "calculation_method":    profit_data.get("calculation_method"),
            "raw_data":              tx,
        }).execute()

        saved += 1

    log.info(f"Saved {saved} transaction(s) to Supabase. ({skipped} failed/skipped)")
    log.info("Refresh your dashboard to see the data.")


if __name__ == "__main__":
    main()
