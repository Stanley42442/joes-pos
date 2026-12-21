import fitz

from fairmoney_statement_parser import parse_fairmoney_statement


def _fairmoney_pdf():
    doc = fitz.open()
    page = doc.new_page(width=600, height=300)
    for x, y, text in [
        (40, 35, "Account Name: De YoungJoe Link Co. Ltd"),
        (40, 55, "Account Number: 4724131210"),
        (40, 100, "Date"),
        (100, 100, "Reference"),
        (180, 100, "Description"),
        (341, 100, "Debit"),
        (400, 100, "Credit"),
        (454, 100, "Charge"),
        (516, 100, "Balance"),
        (40, 130, "01/07/2026"),
        (100, 130, "178286962719381986"),
        (180, 130, "Commission Payout From Commission Wallet"),
        (400, 130, "3,665.00"),
        (523, 130, "3,666.05"),
        (40, 145, "02:33 AM"),
        (100, 145, "0314"),
    ]:
        page.insert_text((x, y), text, fontsize=6.5)
    data = doc.tobytes()
    doc.close()
    return data


def test_fairmoney_extracts_account_and_wrapped_reference():
    rows = parse_fairmoney_statement(_fairmoney_pdf())
    assert len(rows) == 1
    row = rows[0]
    assert row["provider"] == "FairMoney"
    assert row["account_number"] == "4724131210"
    assert row["transaction_date"] == "2026-07-01"
    assert row["transaction_time"] == "02:33:00"
    assert row["reference"] == "1782869627193819860314"
    assert row["credit"] == 3665.0
    assert row["balance_after"] == 3666.05
    assert row["transaction_type"] == "DEPOSIT"
