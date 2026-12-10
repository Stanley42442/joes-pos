-- 007: Owner/worker roles for Joe's POS
-- Existing transaction data is untouched. Dashboard server routes use
-- authenticated sessions plus explicit role checks before service-role access.

create table if not exists public.user_roles (
  user_id uuid primary key references auth.users(id) on delete cascade,
  email text not null,
  role text not null default 'worker' check (role in ('owner', 'worker')),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create index if not exists user_roles_email_lower_idx
  on public.user_roles (lower(email));

alter table public.user_roles enable row level security;

create or replace function public.is_pos_owner()
returns boolean
language sql
stable
security definer
set search_path = public
as $$
  select exists (
    select 1 from public.user_roles
    where user_id = auth.uid() and role = 'owner'
  );
$$;

revoke all on function public.is_pos_owner() from public;
grant execute on function public.is_pos_owner() to authenticated;

drop policy if exists "user_roles_read_own" on public.user_roles;
create policy "user_roles_read_own"
  on public.user_roles for select to authenticated
  using (user_id = auth.uid() or public.is_pos_owner());

-- New accounts are workers by default. Only the exact bootstrap email is owner.
create or replace function public.assign_pos_role_on_signup()
returns trigger
language plpgsql
security definer
set search_path = public
as $$
begin
  insert into public.user_roles (user_id, email, role)
  values (
    new.id,
    lower(coalesce(new.email, '')),
    case
      when lower(coalesce(new.email, '')) = 'benjamingillespie290@gmail.com'
        then 'owner'
      else 'worker'
    end
  )
  on conflict (user_id) do update
    set email = excluded.email,
        role = case
          when excluded.email = 'benjamingillespie290@gmail.com' then 'owner'
          else 'worker'
        end,
        updated_at = now();
  return new;
end;
$$;

drop trigger if exists on_auth_user_created_pos_role on auth.users;
drop trigger if exists on_auth_user_email_changed_pos_role on auth.users;
create trigger on_auth_user_created_pos_role
  after insert on auth.users
  for each row execute function public.assign_pos_role_on_signup();
create trigger on_auth_user_email_changed_pos_role
  after update of email on auth.users
  for each row execute function public.assign_pos_role_on_signup();

-- Bootstrap an account that already exists in Supabase Auth.
insert into public.user_roles (user_id, email, role)
select id, lower(email), 'owner'
from auth.users
where lower(email) = 'benjamingillespie290@gmail.com'
on conflict (user_id) do update
  set email = excluded.email, role = 'owner', updated_at = now();

-- The previous migration allowed every authenticated user to update settings.
-- Restrict that capability to the owner role.
drop policy if exists "authenticated_update" on public.app_settings;
drop policy if exists "owner_update_app_settings" on public.app_settings;
create policy "owner_update_app_settings"
  on public.app_settings
  for update to authenticated
  using (public.is_pos_owner())
  with check (public.is_pos_owner());

comment on table public.user_roles is
  'Joe POS dashboard roles. Owner is bootstrapped by the trusted email trigger; all other new accounts are workers.';
