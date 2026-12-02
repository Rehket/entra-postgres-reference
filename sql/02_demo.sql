-- The demo schema. Run in the "demo" database as an Entra administrator.
-- Access goes to two NOLOGIN roles; Entra principals are made members of them.
-- Names in braces are filled in by deploy.py. Safe to run again.

do $$
begin
  if not exists (select from pg_roles where rolname = 'notes_reader') then
    create role notes_reader nologin;
  end if;
  if not exists (select from pg_roles where rolname = 'notes_writer') then
    create role notes_writer nologin;
  end if;
end $$;

create table if not exists notes (
  id         bigint generated always as identity primary key,
  author     text not null default current_user,
  body       text not null,
  created_at timestamptz not null default now()
);

-- Row-level security keyed on current_user: each role sees and writes only its own notes. This is
-- what makes the identity in the session matter. A person signed in with their own role sees their
-- notes; members signed in through a group role all share one current_user.
alter table notes enable row level security;
drop policy if exists own_notes on notes;
create policy own_notes on notes
  using (author = current_user) with check (author = current_user);
-- The service reads everyone's notes (it reports counts per author).
drop policy if exists service_reads_all on notes;
create policy service_reads_all on notes for select to {app_role} using (true);

grant select on notes to notes_reader;
grant select, insert on notes to notes_writer;

grant notes_writer to {app_role};
grant notes_writer to {person_role};
grant notes_reader to {readers_role};
