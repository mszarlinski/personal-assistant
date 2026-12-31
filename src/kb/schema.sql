create table if not exists config (
  kind text primary key check (kind in ('private','company')),
  body jsonb not null, revision bigint not null, applied_at timestamptz not null default now());
create table if not exists users (id text primary key, email text unique not null);
create table if not exists memberships (
  user_id text references users on delete cascade, group_id text, primary key (user_id, group_id));
create table if not exists connections (
  name text primary key, status text not null,
  detail text, last_success_at timestamptz);
create table if not exists documents (
  id uuid primary key, connection text not null,
  source_id text, title text, link text,
  modified_at timestamptz, seen_fingerprint text,
  state text not null check (state in ('pending','indexed','skipped','failed','purged')),
  reason text, access text[] not null default '{}',
  version bigint not null default 1);
create table if not exists chunks (
  document_id uuid references documents on delete cascade, ordinal int, text text not null,
  primary key (document_id, ordinal));
create table if not exists jobs (
  id bigserial primary key, kind text not null check (kind in ('ingest','project')),
  document_id uuid not null references documents on delete cascade,
  state text not null default 'queued' check (state in ('queued','running','failed')),
  attempts int not null default 0, run_after timestamptz not null default now(), error text);
create unique index if not exists one_queued_job on jobs (document_id, kind) where state = 'queued';
create table if not exists audit (
  id bigserial primary key, at timestamptz not null default now(), user_id text not null,
  query text not null, returned uuid[] not null, dropped int not null);
