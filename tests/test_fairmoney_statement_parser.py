import unittest

import fitz

from fairmoney_statement_parser import (
    is_fairmoney_statement_pdf,
    parse_fairmoney_statement_pdf,
)
from opay_statement_parser import _classify


def make_pdf(text: str) -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((50, 50), text, fontsize=9)
    data = doc.tobytes()
    doc.close()
    return data


class FairMoneyStatementParserTests(unittest.TestCase):
    def test_identifies_and_parses_fairmoney_statement(self):
        pdf = make_pdf("""Account statement
www.fairmoney.io
Date
Reference
Description
Debit
Credit
Charge
Balance
08/07/2026
10:22 AM
178350252719381980
3854
POS Card Purchase/506104*6474
15,000.00
75.00
76,330.55
08/07/2026
10:23 AM
178350253219381921
0813
Sent to Customer Name
2,000.00
20.00
74,310.55
08/07/2026
10:23 AM
178350253719381921
0814
7.5% VAT Charge on FeeDebit
1.50
74,308.55
08/07/2026
10:23 AM
178350254019381921
0815
Stamp Duty on Electronic Fund Transfer
50.00
74,258.55
""")
        self.assertTrue(is_fairmoney_statement_pdf(pdf))
        rows = parse_fairmoney_statement_pdf(pdf)
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0]["type"], "WITHDRAWAL")
        self.assertEqual(rows[0]["amount"], 15000.0)
        self.assertEqual(rows[0]["statement_charge"], 75.0)
        self.assertEqual(rows[0]["reference"], "1783502527193819803854")
        self.assertEqual(rows[1]["type"], "TRANSFER")
        self.assertEqual(rows[1]["reference"], "1783502532193819210813")
        self.assertEqual(rows[1]["statement_provider_fee"], 71.5)
        self.assertEqual(rows[2]["type"], "INTERNAL")
        self.assertEqual(rows[3]["type"], "INTERNAL")

    def test_bank_fees_are_internal(self):
        pdf = make_pdf("""Account statement
www.fairmoney.io
08/07/2026
10:24 AM
123456789
7.5% VAT Charge on FeeDebit
3.83
86,470.09
""")
        rows = parse_fairmoney_statement_pdf(pdf)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["type"], "INTERNAL")

    def test_opay_pos_card_purchase_is_withdrawal(self):
        self.assertEqual(_classify("POS Card Purchase/539923*5058"), ("WITHDRAWAL", "DEBIT"))
        self.assertEqual(_classify("Withdrawal and Payment"), ("WITHDRAWAL", "DEBIT"))


if __name__ == "__main__":
    unittest.main()
