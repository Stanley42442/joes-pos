# Bank statement import

## Separation from POS transactions

Manual bank-statement imports are stored in `public.statement_transactions`, not
`public.transactions`. This is intentional: bank debits, internal transfers,
fees, and interest must not be counted as POS sales or used in the POS profit
calculator.

Apply `supabase/migrations/20261211000000_statement_transactions.sql` before
using the updated `/upload-statement` endpoint. The migration is versioned in
this repository and is not applied automatically by the parser. Row-level
security is enabled, but no authenticated-user read policy is added yet. This
keeps imported bank statements private until the dashboard's owner/worker
permissions are explicitly applied to this table.

## Supported statement formats

### OPay

- Excel workbook with Wallet Account Transactions and Savings Account Transactions.
- OPay account-statement PDF (field-per-line layout).
- OPay transaction-report PDF (single-line signed amount layout).

The Excel parser reads all worksheets and scopes duplicate detection to the
account type. The same reference/date on Wallet and Savings is retained as two
account movements. It also retains value date, debit, credit, balance, channel,
account name, and account number where the statement supplies them.

### FairMoney

- Account-statement PDF with Date, Reference, Description, Debit, Credit,
  Charge, and Balance columns.
- Wrapped reference and description text is reconstructed from PDF word
  positions. Numeric cells are assigned using the right edges of the printed
  columns.

## Normalized record fields

The destination table retains provider, account identity, transaction date and
time, value date, reference, description, transaction classification,
direction, amount, debit, credit, charge, running balance, channel, source-file
SHA-256, source fingerprint, and raw extracted fragments.

Unknown descriptions remain `UNKNOWN`; they are not guessed to be transfers.
Classifications are provisional rules and should be reviewed against the
merchant's statement examples before being used for accounting decisions.

## Upload behavior

`POST /upload-statement` identifies the provider from the supported statement
format, parses the file, and upserts movements into
`statement_transactions`. It does not calculate POS profit or write bank
statement rows into the POS `transactions` table.

## Validation

Run:

```bash
pip install -r requirements.txt
pip install -r requirements-dev.txt
python -m compileall -q .
pytest -q
```
