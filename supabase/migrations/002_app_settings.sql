-- ============================================================
-- POS Dashboard — App Settings
-- Stores user-configurable options, starting with the
-- preferred hour to run the nightly pipeline.
-- ============================================================

create table public.app_settings (
  key         text primary key,
  value       text not null,
  description text,
  updated_at  timestamptz not null default now()
);

comment on table public.app_settings is
  'User-configurable application settings. Edit values directly in the Supabase table editor.';

-- Seed default: run pipeline at 11 PM (hour 23, UTC)
-- Change the value to any hour 0-23 to shift the run time.
-- Remember: Supabase Edge Functions run in UTC — adjust for WAT (UTC+1) accordingly.
-- e.g. to run at 8 PM WAT, set value to '19' (8 PM WAT = 7 PM UTC)
insert into public.app_settings (key, value, description) values
  (
    'pipeline_run_hour',
    '22',
    'UTC hour (0-23) at which the nightly pipeline runs. WAT is UTC+1, so 22 = 11 PM WAT.'
  );

-- RLS
alter table public.app_settings enable row level security;

create policy "authenticated_read" on public.app_settings
  for select using (auth.role() = 'authenticated');

create policy "service_role_all" on public.app_settings
  for all using (auth.jwt() ->> 'role' = 'service_role');

-- updated_at trigger
create trigger app_settings_updated_at
  before update on public.app_settings
  for each row execute function public.set_updated_at();
