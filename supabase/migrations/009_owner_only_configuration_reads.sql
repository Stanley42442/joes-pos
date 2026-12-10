-- 009: Keep configuration and operational settings private to owners.
-- Workers retain read access to POS reporting tables (transactions, emails,
-- terminals and pipeline runs), but cannot read application configuration.

drop policy if exists "authenticated_read" on public.app_settings;
drop policy if exists "owner_read_app_settings" on public.app_settings;
create policy "owner_read_app_settings"
  on public.app_settings
  for select to authenticated
  using (public.is_pos_owner());

drop policy if exists "authenticated_read" on public.provider_settings;
drop policy if exists "owner_read_provider_settings" on public.provider_settings;
create policy "owner_read_provider_settings"
  on public.provider_settings
  for select to authenticated
  using (public.is_pos_owner());

drop policy if exists "authenticated_read" on public.provider_configs;
drop policy if exists "owner_read_provider_configs" on public.provider_configs;
create policy "owner_read_provider_configs"
  on public.provider_configs
  for select to authenticated
  using (public.is_pos_owner());

drop policy if exists "authenticated_read" on public.authorized_senders;
drop policy if exists "owner_read_authorized_senders" on public.authorized_senders;
create policy "owner_read_authorized_senders"
  on public.authorized_senders
  for select to authenticated
  using (public.is_pos_owner());
