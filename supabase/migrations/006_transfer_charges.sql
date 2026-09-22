-- ============================================================
-- Migration 006: VAT + Stamp Duty (editable transfer charges)
-- ============================================================
-- Adds three government-mandated transfer charge settings to
-- app_settings so Joe can update them from the dashboard if
-- the government changes the rates in the future.
--
-- Also adds an authenticated UPDATE policy so the frontend
-- can save changes (currently app_settings is read-only for
-- authenticated users — only service_role can write).
-- ============================================================

-- ── 1. Insert the three configurable charge rows ─────────────
INSERT INTO public.app_settings (key, value, description) VALUES
  (
    'transfer_vat_rate',
    '0.075',
    'VAT rate applied to the bank''s transfer service fee (7.5% = 0.075). '
    'Mandated by FIRS — update here if the government changes the rate.'
  ),
  (
    'transfer_stamp_duty_flat',
    '50',
    'Flat stamp duty in ₦ deducted by the bank on every outgoing transfer '
    'at or above the threshold. Currently ₦50 as mandated by the CBN.'
  ),
  (
    'transfer_stamp_duty_threshold',
    '10000',
    'Minimum transfer amount in ₦ that triggers stamp duty. '
    'Currently ₦10,000 as mandated by the CBN.'
  )
ON CONFLICT (key) DO NOTHING;

-- ── 2. Allow authenticated users (Joe via the dashboard) to
--       update app_settings rows ────────────────────────────
CREATE POLICY "authenticated_update"
  ON public.app_settings
  FOR UPDATE
  USING (auth.role() = 'authenticated');
