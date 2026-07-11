-- ─────────────────────────────────────────────────────────────────────────────
-- Migration 004: Add direction column to transactions
--
-- Adds a DEBIT/CREDIT label to every transaction so the dashboard can
-- distinguish money leaving the account from money arriving.
--
-- Rules (applied by the AI during extraction):
--   CREDIT  — money or profit ARRIVING for the merchant
--               e.g. POS cash withdrawal fee earned, inbound settlement,
--               deposit received, commission on airtime/data/bills
--   DEBIT   — money LEAVING the merchant account
--               e.g. outgoing transfer, bill payment made on behalf of customer
--
-- NULL is allowed for legacy rows and webhook-sourced transactions where
-- direction wasn't extracted.
-- ─────────────────────────────────────────────────────────────────────────────

alter table public.transactions
  add column if not exists direction text
    check (direction in ('DEBIT', 'CREDIT'))
    default null;

comment on column public.transactions.direction is
  'DEBIT = money leaving the account; CREDIT = money arriving / profit earned. NULL = unknown.';

-- Index for dashboard queries that filter by direction
create index if not exists idx_transactions_direction
  on public.transactions(direction);

-- Expose direction through the existing daily summary view
-- (Drop and recreate so the view includes the new column)
drop view if exists public.daily_transaction_summary;

create view public.daily_transaction_summary
  with (security_invoker = on)
as
select
  t.transaction_date,
  t.provider,
  t.terminal_id,
  ter.nickname,
  t.transaction_type,
  t.direction,
  count(*)              as transaction_count,
  sum(t.amount)         as total_amount,
  sum(t.customer_charge) as total_revenue,
  sum(t.provider_fee)   as total_fees,
  sum(t.profit)         as total_profit
from public.transactions t
left join public.terminals ter
  on ter.terminal_id = t.terminal_id
where t.status = 'SUCCESSFUL'
group by
  t.transaction_date, t.provider, t.terminal_id,
  ter.nickname, t.transaction_type, t.direction;

comment on view public.daily_transaction_summary is
  'Pre-aggregated view for the dashboard. Filters to SUCCESSFUL transactions only.';
