-- 008: Tighten privileges on role helper functions.
-- Trigger functions are invoked by PostgreSQL triggers, not directly through PostgREST.
revoke all on function public.assign_pos_role_on_signup() from PUBLIC, anon, authenticated;
revoke all on function public.is_pos_owner() from PUBLIC, anon, authenticated;
grant execute on function public.is_pos_owner() to authenticated;
