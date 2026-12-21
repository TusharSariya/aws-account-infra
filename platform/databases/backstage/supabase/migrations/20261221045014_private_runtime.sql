-- These names must match schemaPrefix in the reviewed portal image.
do $$
declare
  s text;
begin
  foreach s in array array['portal_app','portal_auth','portal_catalog','portal_kubernetes',
                           'portal_permission','portal_search','portal_user-settings']
  loop
    execute format('create schema if not exists %I', s);
    execute format('revoke all on schema %I from public, anon, authenticated', s);
    execute format('grant usage, create on schema %I to portal_runtime', s);
  end loop;
end
$$;
alter role portal_runtime set search_path = portal_app;
