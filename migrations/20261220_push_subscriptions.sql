-- GoldVault Push Subscriptions migration (2026-12-20)
-- Supports standard Web Push (VAPID: iOS Safari PWA, Android Chrome, Desktop) and future FCM tokens.

create table if not exists public.push_subscriptions (
  id text primary key default ('ps_' || substr(md5(random()::text || clock_timestamp()::text), 1, 16)),
  user_id uuid not null,
  kind text not null default 'web_push' check (kind in ('web_push', 'fcm')),
  endpoint text not null,
  p256dh text,
  auth text,
  platform text,
  user_agent text,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  unique (user_id, endpoint)
);

create index if not exists idx_push_subscriptions_user
  on public.push_subscriptions (user_id);

alter table public.push_subscriptions enable row level security;

do $$
begin
  if not exists (
    select 1 from pg_policies
    where schemaname = 'public' and tablename = 'push_subscriptions' and policyname = 'push_subscriptions_own'
  ) then
    create policy push_subscriptions_own on public.push_subscriptions
      for all using (auth.uid() = user_id) with check (auth.uid() = user_id);
  end if;
end $$;
