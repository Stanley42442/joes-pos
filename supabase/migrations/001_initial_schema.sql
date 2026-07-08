-- ============================================================
-- POS Dashboard — Initial Schema
-- Run via: supabase db push
-- ============================================================

-- Extensions
create extension if not exists "uuid-ossp";
create extension if not exists "pg_cron";   -- needed if you ever want DB-level scheduling

-- ─────────────────────────────────────────────────────────
-- 1. PROVIDER SETTINGS
--    One row per payment provider. User edits these rates
--    in the Supabase dashboard — no code changes needed.
-- ─────────────────────────────────────────────────────────
create table public.provider_settings (
  id                                uuid        default uuid_generate_v4() primary key,
  provider_name                     text        not null unique,   -- 'moniepoint' | 'opay' | 'palmpay'

  -- Withdrawal: customer pays ₦X per ₦Y band (e.g. ₦100 per ₦5,000)
  withdrawal_customer_charge_per_tier  numeric(10,2) not null default 100,
  withdrawal_tier_step                 numeric(10,2) not null default 5000,
  withdrawal_provider_fee_flat         numeric(10,2) not null default 0,
  withdrawal_provider_fee_percentage   numeric(7,6)  not null default 0,      -- e.g. 0.005 = 0.5%

  -- Transfer
  transfer_customer_charge          numeric(10,2) not null default 50,
  transfer_provider_fee             numeric(10,2) not null default 20,

  -- Deposit (cash-in)
  deposit_customer_charge           numeric(10,2) not null default 0,
  deposit_provider_fee              numeric(10,2) not null default 0,

  -- VAS commissions (all percentages as decimals: 0.005 = 0.5%)
  airtime_commission_percentage     numeric(7,6) not null default 0.005,
  data_commission_percentage        numeric(7,6) not null default 0.010,
  electricity_commission_percentage numeric(7,6) not null default 0.005,
  tv_commission_percentage          numeric(7,6) not null default 0.005,
  betting_commission_percentage     numeric(7,6) not null default 0.005,
  bills_commission_percentage       numeric(7,6) not null default 0.005,

  -- Meta
  is_active                         boolean      not null default true,
  notes                             text,
  created_at                        timestamptz  not null default now(),
  updated_at                        timestamptz  not null default now()
);

comment on table public.provider_settings is
  'Merchant rate configuration per payment provider. Edit rows directly in the Supabase dashboard.';

comment on column public.provider_settings.withdrawal_customer_charge_per_tier is
  'How much the customer pays per tier band. e.g. ₦100 per ₦5,000 withdrawn.';

comment on column public.provider_settings.withdrawal_provider_fee_percentage is
  'What the provider takes as a percentage of withdrawal amount. e.g. 0.005 = 0.5%.';


-- ─────────────────────────────────────────────────────────
-- 2. TERMINALS
--    One row per physical POS machine.
-- ─────────────────────────────────────────────────────────
create table public.terminals (
  id            uuid  default uuid_generate_v4() primary key,
  terminal_id   text  not null unique,          -- matches what the AI extracts from emails
  provider_name text  not null references public.provider_settings(provider_name),
  nickname      text,                            -- e.g. "Shop Front", "Store 2"
  location      text,
  is_active     boolean not null default true,
  created_at    timestamptz not null default now()
);

comment on table public.terminals is
  'Registered POS terminals. The terminal_id must match the value extracted from settlement emails.';


-- ─────────────────────────────────────────────────────────
-- 3. PROCESSED EMAILS
--    Duplicate prevention registry.
-- ─────────────────────────────────────────────────────────
create table public.processed_emails (
  id                  uuid        default uuid_generate_v4() primary key,

  -- Primary duplicate key (RFC 2822 Message-ID header)
  message_id          text        unique,

  -- Secondary duplicate key (fallback for providers with bad headers)
  sender_email        text        not null,
  email_date          date        not null,

  -- Context
  provider            text,
  subject             text,
  received_at         timestamptz not null default now(),
  has_attachments     boolean     not null default false,
  transaction_count   integer     not null default 0,

  -- Processing outcome
  processing_status   text        not null default 'pending'
    check (processing_status in ('pending', 'success', 'failed', 'skipped')),
  error_message       text,
  ai_provider_used    text,       -- which AI actually succeeded: 'gemini' | 'groq' | 'together'

  created_at          timestamptz not null default now(),

  -- Composite unique: same sender on same calendar date = duplicate
  unique (sender_email, email_date)
);

comment on table public.processed_emails is
  'Audit log of every settlement email seen. Two-layer duplicate guard: Message-ID (primary) + sender+date (fallback).';


-- ─────────────────────────────────────────────────────────
-- 4. TRANSACTIONS
--    Individual POS transactions extracted from emails.
-- ─────────────────────────────────────────────────────────
create table public.transactions (
  id                    uuid  default uuid_generate_v4() primary key,
  processed_email_id    uuid  references public.processed_emails(id) on delete cascade,

  -- Identity
  terminal_id           text,
  provider              text  not null,
  transaction_type      text  not null check (transaction_type in (
    'WITHDRAWAL', 'TRANSFER', 'DEPOSIT',
    'AIRTIME', 'DATA', 'ELECTRICITY', 'TV', 'BETTING', 'BILLS',
    'REVERSAL', 'UNKNOWN'
  )),

  -- Transaction details
  amount                numeric(12,2) not null,
  status                text          not null default 'SUCCESSFUL',
  transaction_date      date,
  transaction_reference text,

  -- Profit breakdown (populated by the JS profit calculator before insert)
  customer_charge       numeric(10,2) not null default 0,
  provider_fee          numeric(10,2) not null default 0,
  profit                numeric(10,2) generated always as (customer_charge - provider_fee) stored,
  calculation_method    text,

  -- Raw AI output (useful for debugging extractions)
  raw_data              jsonb,

  created_at            timestamptz   not null default now()
);

comment on table public.transactions is
  'Individual POS transactions. profit is auto-computed as customer_charge minus provider_fee.';


-- ─────────────────────────────────────────────────────────
-- 5. PIPELINE RUNS
--    Audit log written by the Supabase Edge Function
--    after each nightly trigger.
-- ─────────────────────────────────────────────────────────
create table public.pipeline_runs (
  id              uuid        default uuid_generate_v4() primary key,
  triggered_at    timestamptz not null default now(),
  status          text        not null check (status in ('success', 'failed', 'timeout')),
  http_status     integer,
  result          jsonb,
  created_at      timestamptz not null default now()
);

comment on table public.pipeline_runs is
  'One row per nightly cron trigger. Lets you verify the Edge Function is firing.';


-- ─────────────────────────────────────────────────────────
-- 6. VIEWS
-- ─────────────────────────────────────────────────────────

-- Daily profit by terminal and type
create or replace view public.daily_profit_summary as
select
  t.transaction_date,
  t.provider,
  t.terminal_id,
  ter.nickname        as terminal_nickname,
  t.transaction_type,
  count(*)            as transaction_count,
  sum(t.amount)       as total_volume,
  sum(t.customer_charge) as total_revenue,
  sum(t.provider_fee)    as total_cost,
  sum(t.profit)          as total_profit
from public.transactions t
left join public.terminals ter on ter.terminal_id = t.terminal_id
where t.status = 'SUCCESSFUL'
group by
  t.transaction_date, t.provider, t.terminal_id,
  ter.nickname, t.transaction_type;

comment on view public.daily_profit_summary is
  'Pre-aggregated view for the dashboard. Filters to SUCCESSFUL transactions only.';


-- Monthly rollup per terminal
create or replace view public.monthly_profit_summary as
select
  date_trunc('month', t.transaction_date) as month,
  t.provider,
  t.terminal_id,
  ter.nickname                            as terminal_nickname,
  count(*)                                as transaction_count,
  sum(t.amount)                           as total_volume,
  sum(t.customer_charge)                  as total_revenue,
  sum(t.provider_fee)                     as total_cost,
  sum(t.profit)                           as total_profit
from public.transactions t
left join public.terminals ter on ter.terminal_id = t.terminal_id
where t.status = 'SUCCESSFUL'
group by
  date_trunc('month', t.transaction_date),
  t.provider, t.terminal_id, ter.nickname;


-- ─────────────────────────────────────────────────────────
-- 7. INDEXES
-- ─────────────────────────────────────────────────────────
create index idx_transactions_date         on public.transactions(transaction_date desc);
create index idx_transactions_provider     on public.transactions(provider);
create index idx_transactions_terminal     on public.transactions(terminal_id);
create index idx_transactions_type         on public.transactions(transaction_type);
create index idx_transactions_email_id     on public.transactions(processed_email_id);
create index idx_processed_emails_date     on public.processed_emails(email_date desc);
create index idx_processed_emails_status   on public.processed_emails(processing_status);
create index idx_pipeline_runs_triggered   on public.pipeline_runs(triggered_at desc);


-- ─────────────────────────────────────────────────────────
-- 8. updated_at TRIGGER
-- ─────────────────────────────────────────────────────────
create or replace function public.set_updated_at()
returns trigger language plpgsql as $$
begin
  new.updated_at = now();
  return new;
end;
$$;

create trigger provider_settings_updated_at
  before update on public.provider_settings
  for each row execute function public.set_updated_at();


-- ─────────────────────────────────────────────────────────
-- 9. ROW LEVEL SECURITY
--    Service role key (used by the Python pipeline) bypasses
--    RLS automatically. These policies cover the dashboard
--    frontend if it ever uses the anon/authenticated key.
-- ─────────────────────────────────────────────────────────
alter table public.provider_settings  enable row level security;
alter table public.terminals           enable row level security;
alter table public.processed_emails    enable row level security;
alter table public.transactions        enable row level security;
alter table public.pipeline_runs       enable row level security;

-- Read-only for authenticated dashboard users
create policy "authenticated_read" on public.provider_settings
  for select using (auth.role() = 'authenticated');

create policy "authenticated_read" on public.terminals
  for select using (auth.role() = 'authenticated');

create policy "authenticated_read" on public.processed_emails
  for select using (auth.role() = 'authenticated');

create policy "authenticated_read" on public.transactions
  for select using (auth.role() = 'authenticated');

create policy "authenticated_read" on public.pipeline_runs
  for select using (auth.role() = 'authenticated');

-- Full access for service role (the Python pipeline uses this)
create policy "service_role_all" on public.provider_settings
  for all using (auth.jwt() ->> 'role' = 'service_role');

create policy "service_role_all" on public.terminals
  for all using (auth.jwt() ->> 'role' = 'service_role');

create policy "service_role_all" on public.processed_emails
  for all using (auth.jwt() ->> 'role' = 'service_role');

create policy "service_role_all" on public.transactions
  for all using (auth.jwt() ->> 'role' = 'service_role');

create policy "service_role_all" on public.pipeline_runs
  for all using (auth.jwt() ->> 'role' = 'service_role');


-- ─────────────────────────────────────────────────────────
-- 10. SEED: Default provider settings
--     Update the rate columns in Supabase Dashboard →
--     Table Editor → provider_settings
-- ─────────────────────────────────────────────────────────
insert into public.provider_settings (provider_name, notes) values
  ('moniepoint', 'Update all rate columns to match your Moniepoint merchant agreement'),
  ('opay',       'Update all rate columns to match your OPay merchant agreement'),
  ('palmpay',    'Update all rate columns to match your PalmPay merchant agreement')
on conflict (provider_name) do nothing;
