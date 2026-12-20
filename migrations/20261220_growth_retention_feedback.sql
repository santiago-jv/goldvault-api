-- GoldVault Growth, Retention & Feedback migration (2026-12-20)
-- Safe to run multiple times (idempotent).

-- 1. Profile email + retention digest preference
alter table if exists public.profiles
  add column if not exists email text,
  add column if not exists email_digest_enabled boolean not null default true;

-- 2. In-app user feedback & bug reports
create table if not exists public.user_feedback (
  id text primary key default ('fb_' || substr(md5(random()::text || clock_timestamp()::text), 1, 16)),
  user_id uuid not null,
  category text not null default 'idea' check (category in ('idea', 'bug', 'other')),
  message text not null,
  app_version text,
  platform text,
  screen text,
  created_at timestamptz not null default now()
);

create index if not exists idx_user_feedback_user_created
  on public.user_feedback (user_id, created_at desc);

alter table public.user_feedback enable row level security;

do $$
begin
  if not exists (
    select 1 from pg_policies
    where schemaname = 'public' and tablename = 'user_feedback' and policyname = 'user_feedback_own'
  ) then
    create policy user_feedback_own on public.user_feedback
      for all using (auth.uid() = user_id) with check (auth.uid() = user_id);
  end if;
end $$;

-- 3. Idempotent retention email delivery log
create table if not exists public.retention_emails_log (
  id bigserial primary key,
  user_id uuid not null,
  email_kind text not null,
  period_key text not null,
  sent_at timestamptz not null default now(),
  unique (user_id, email_kind, period_key)
);

create index if not exists idx_retention_emails_log_user
  on public.retention_emails_log (user_id, sent_at desc);

alter table public.retention_emails_log enable row level security;
