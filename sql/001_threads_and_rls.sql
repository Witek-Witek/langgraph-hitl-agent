-- 001_threads_and_rls.sql
-- Thread registry + default deny (RLS with no policies) on the whole public schema.
-- Idempotent: safe to re-run.
--
-- NOTE: having no policies is INTENTIONAL. The backend connects as the table owner
-- (RLS does not apply to it); the anon/authenticated roles see nothing.
-- Do NOT add policies, do NOT use FORCE ROW LEVEL SECURITY.

create table if not exists threads (
  user_id    uuid        not null,
  thread_id  uuid        not null,
  label      text,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  primary key (user_id, thread_id)
);

create index if not exists idx_threads_user_updated
  on threads (user_id, updated_at desc);

alter table threads                enable row level security;
alter table checkpoints            enable row level security;
alter table checkpoint_writes      enable row level security;
alter table checkpoint_blobs       enable row level security;
alter table checkpoint_migrations  enable row level security;