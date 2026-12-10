-- 010: Use an empty search_path in security-definer role functions.
-- All application objects are explicitly schema-qualified.
create or replace function public.is_pos_owner()
returns boolean
language sql
stable
security definer
set search_path = ''
as $$
  select exists (
    select 1
    from public.user_roles
    where user_id = auth.uid()
      and role = 'owner'
  );
$$;

create or replace function public.assign_pos_role_on_signup()
returns trigger
language plpgsql
security definer
set search_path = ''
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
        updated_at = pg_catalog.now();
  return new;
end;
$$;

revoke all on function public.assign_pos_role_on_signup() from PUBLIC, anon, authenticated;
revoke all on function public.is_pos_owner() from PUBLIC, anon, authenticated;
grant execute on function public.is_pos_owner() to authenticated;
