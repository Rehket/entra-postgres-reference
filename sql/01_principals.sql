-- Login roles for Entra principals. Run in the "postgres" database, signed in as an Entra
-- administrator: the pgaadauth_* functions exist only there, and only Entra administrators may
-- call them. Each role is bound to the principal's object ID, not its name, so renaming the
-- principal in Entra doesn't hand the role to someone else.
--
-- Names in braces are filled in by deploy.py. Safe to run again: existing roles are skipped.

-- The container app's managed identity. Its user name is the identity's name.
select pgaadauth_create_principal_with_oid({app_name}, {app_oid}, 'service', false, false)
where not exists (select from pg_roles where rolname = {app_name});

-- The GitHub Actions identity.
select pgaadauth_create_principal_with_oid({ci_name}, {ci_oid}, 'service', false, false)
where {ci_name} <> '' and not exists (select from pg_roles where rolname = {ci_name});

-- A person, with a role of their own. Their user name is their UPN.
select pgaadauth_create_principal_with_oid({person_name}, {person_oid}, 'user', false, false)
where not exists (select from pg_roles where rolname = {person_name});

-- A group. Members sign in with the GROUP's name as the user name and their own token; the
-- session then runs as this one role, whoever the member is.
select pgaadauth_create_principal_with_oid({readers_name}, {readers_oid}, 'group', false, false)
where not exists (select from pg_roles where rolname = {readers_name});
