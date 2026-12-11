import io
import openpyxl

from opay_statement_parser import parse_opay_excel, _classify


def _workbook_bytes():
    wb = openpyxl.Workbook()
    wallet = wb.active
    wallet.title = "Wallet Account Transactions"
    savings = wb.create_sheet("Savings Account Transactions")
    header = ["Trans. Date", "Value Date", "Description", "Debit(₦)", "Credit(₦)", "Balance After(₦)", "Channel", "Transaction Reference"]
    for ws in (wallet, savings):
        ws.append(["Statement"])
        ws.append(header)
    wallet.append(["01 Nov 2026 10:00:16", "01 Nov 2026", "Transfer to Merchant", "100.00", "--", "0.00", "Mobile", "SAME-REF"])
    savings.append(["01 Nov 2026 10:00:16", "01 Nov 2026", "Transfer from Wallet", "--", "100.00", "100.00", "Mobile", "SAME-REF"])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def test_opay_keeps_same_reference_on_separate_accounts():
    rows = parse_opay_excel(_workbook_bytes())
    assert len(rows) == 2
    assert {r["account_type"] for r in rows} == {"WALLET", "SAVINGS"}


def test_opay_preserves_statement_columns():
    rows = parse_opay_excel(_workbook_bytes())
    wallet = next(r for r in rows if r["account_type"] == "WALLET")
    assert wallet["value_date"] == "2026-11-01"
    assert wallet["balance_after"] == 0.0
    assert wallet["channel"] == "Mobile"
    assert wallet["debit"] == 100.0


def test_unknown_descriptions_are_not_assumed_transfers():
    assert _classify("Unrecognised bank movement") == ("UNKNOWN", None)
