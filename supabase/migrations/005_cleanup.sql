-- ============================================================
-- Migration 005: Cleanup — make migration files match live DB
-- ============================================================
-- These were all applied directly in the Supabase dashboard.
-- This migration documents them so a fresh DB rebuild works.
-- Safe to run on the live DB — all ALTER ... IF NOT EXISTS are
-- no-ops when the column already exists.
-- ============================================================

-- ── 1. Fix transactions.transaction_type constraint ──────────
-- REVERSAL and UNKNOWN exist in the code but were missing from
-- the live constraint, so the AI labelling either would cause
-- a DB constraint violation on insert.
-- Also documents the TV subtypes (DSTV, GOTV, STARTIMES) and
-- NEPA that were added to the live DB outside of migrations.
ALTER TABLE public.transactions
  DROP CONSTRAINT transactions_transaction_type_check;

ALTER TABLE public.transactions
  ADD CONSTRAINT transactions_transaction_type_check
  CHECK (transaction_type IN (
    'WITHDRAWAL',
    'TRANSFER',
    'DEPOSIT',
    'AIRTIME',
    'DATA',
    'ELECTRICITY', 'NEPA',
    'TV', 'DSTV', 'GOTV', 'STARTIMES',
    'BETTING',
    'BILLS',
    'INTERNAL',
    'REVERSAL',
    'UNKNOWN'
  ));

-- ── 2. Fix pipeline_runs.status constraint ────────────────────
-- Live DB had 'ok' but not 'timeout'. Code emits both.
ALTER TABLE public.pipeline_runs
  DROP CONSTRAINT pipeline_runs_status_check;

ALTER TABLE public.pipeline_runs
  ADD CONSTRAINT pipeline_runs_status_check
  CHECK (status IN ('success', 'failed', 'ok', 'timeout'));

-- ── 3. Document processed_emails columns added via dashboard ──
ALTER TABLE public.processed_emails
  ADD COLUMN IF NOT EXISTS email_time    time without time zone,
  ADD COLUMN IF NOT EXISTS processed_at  timestamptz NOT NULL DEFAULT now(),
  ADD COLUMN IF NOT EXISTS user_id       text        NOT NULL DEFAULT 'default_user';
