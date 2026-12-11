-- Preserve complete bank-statement movements separately from POS profit transactions.
-- This prevents bank debits, fees, and internal transfers from inflating POS revenue.

create table if not exists public.statement_transactions (
  id uuid primary key default gen_random_uuid(),
  provider text not null,
  account_name text,
  account_number text not null default 'UNKNOWN',
  account_type text,
  transaction_date date not null,
  transaction_time time,
  value_date date,
  transaction_reference text,
  description text not null,
  transaction_type text not null default 'UNKNOWN',
  direction text check (direction in ('DEBIT', 'CREDIT')),
  amount numeric(14,2) not null,
  debit numeric(14,2),
  credit numeric(14,2),
  charge numeric(14,2),
  balance_after numeric(14,2),
  channel text,
  source_file_sha256 text,
  source_fingerprint text not null,
  raw_data jsonb,
  created_at timestamptz not null default now(),
  constraint statement_transactions_provider_fingerprint_key
    unique (provider, account_number, source_fingerprint)
);

create index if not exists idx_statement_transactions_date
  on public.statement_transactions (transaction_date desc);
create index if not exists idx_statement_transactions_provider
  on public.statement_transactions (provider);
create index if not exists idx_statement_transactions_reference
  on public.statement_transactions (transaction_reference)
  where transaction_reference is not null;

alter table public.statement_transactions enable row level security;

-- No authenticated-user policy is created yet. Bank statement data remains
-- inaccessible through client roles until the dashboard's owner/worker access
-- rules are explicitly defined. The backend service-role client bypasses RLS.
