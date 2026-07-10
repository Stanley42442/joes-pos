-- ============================================================
-- POS Dashboard — Migration 003
-- Adds FairMoney provider + webhook dedup index
-- Run via: supabase db push
-- ============================================================

-- ── 1. Add FairMoney to provider_settings seed ───────────────
-- (Telepoint will be added once the provider name is confirmed)
insert into public.provider_settings (provider_name, notes) values
  ('fairmoney', 'Update all rate columns to match your FairMoney/PayForce merchant agreement')
on conflict (provider_name) do nothing;

-- ── 2. Update palmpay → not used by Joe, but keep for schema integrity ───────
-- No action needed, just leave it seeded.

-- ── 3. Add webhook_event_id column for Moniepoint dedup ──────
-- Stores the moniepoint-webhook-id header so we can detect
-- retried deliveries independently of transaction_reference.
alter table public.transactions
  add column if not exists webhook_event_id text;

-- Unique index: one row per webhook event ID
-- Partial index so it only applies to moniepoint webhook rows
create unique index if not exists idx_transactions_webhook_event_id
  on public.transactions(webhook_event_id)
  where webhook_event_id is not null;

-- ── 4. Index on calculation_method for filtering webhook rows ─
-- Useful for a future job that backfills profit on webhook rows
create index if not exists idx_transactions_calc_method
  on public.transactions(calculation_method)
  where calculation_method = 'webhook_pending_calc';

comment on column public.transactions.webhook_event_id is
  'Moniepoint moniepoint-webhook-id header value. Used for idempotent retry detection.';
