-- SecureFix AI: projects, scans and findings with Row Level Security.
-- Run in Supabase Dashboard > SQL Editor after 0001 and 0002.
--
-- Who can do what:
--   * Users can READ only their own rows (enforced by RLS below).
--   * Users can DELETE their own projects (scans and findings go with them).
--   * Everything else (creating scans, saving findings, updating status) is done
--     by the FastAPI backend with the service role key, which bypasses RLS.
--     Clients can never fake scan results or edit another user's data.

-- ---------------------------------------------------------------------------
-- Replace the old, unused projects table (it had owner_id instead of user_id).
-- Safety: only drops it when it is EMPTY; otherwise the whole migration stops.
-- ---------------------------------------------------------------------------
do $$
begin
  if exists (
    select 1 from information_schema.columns
    where table_schema = 'public' and table_name = 'projects' and column_name = 'owner_id'
  ) then
    if exists (select 1 from public.projects) then
      raise exception 'Old public.projects table has data; not dropping it. Migrate it manually.';
    end if;
    drop table public.projects cascade;
  end if;
end;
$$;

-- ---------------------------------------------------------------------------
-- Projects: one uploaded codebase
-- ---------------------------------------------------------------------------
create table if not exists public.projects (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users (id) on delete cascade,
  name text not null check (char_length(name) between 1 and 120),
  language text not null check (language in ('python', 'javascript', 'typescript', 'php', 'java')),
  source text not null default 'zip upload',
  created_at timestamptz not null default now(),
  last_scan_at timestamptz
);

create index if not exists projects_user_id_idx on public.projects (user_id);

-- ---------------------------------------------------------------------------
-- Scans: one run of the Extract -> Semgrep -> AI -> Verify pipeline
-- ---------------------------------------------------------------------------
create table if not exists public.scans (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users (id) on delete cascade,
  project_id uuid not null references public.projects (id) on delete cascade,
  status text not null default 'queued' check (status in ('queued', 'running', 'done', 'failed')),
  stage text check (stage in ('extract', 'semgrep', 'ai', 'verify')),
  progress smallint not null default 0 check (progress between 0 and 100),
  counts jsonb not null default '{"critical":0,"high":0,"medium":0,"low":0}'::jsonb,
  log jsonb not null default '[]'::jsonb,
  error text,
  started_at timestamptz not null default now(),
  finished_at timestamptz
);

create index if not exists scans_user_id_idx on public.scans (user_id);
create index if not exists scans_project_id_idx on public.scans (project_id, started_at desc);

-- ---------------------------------------------------------------------------
-- Findings: one vulnerability Semgrep reported
-- ---------------------------------------------------------------------------
create table if not exists public.findings (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users (id) on delete cascade,
  project_id uuid not null references public.projects (id) on delete cascade,
  scan_id uuid not null references public.scans (id) on delete cascade,

  -- What Semgrep found
  rule text not null,
  title text not null,
  severity text not null check (severity in ('critical', 'high', 'medium', 'low')),
  file text not null,
  line integer not null check (line > 0),
  snippet text,
  cwe text,
  cwe_name text,
  owasp text,

  -- AI fix (filled in later by the Gemini step)
  explanation text,
  attack text,
  fix_before text,
  fix_after text,
  confidence real check (confidence between 0 and 1),

  -- Verification result (filled in later by the verify step):
  -- {"status": "passed" | "failed", "syntax_ok": bool, "rescan_clean": bool, ...}
  verification jsonb,

  status text not null default 'open' check (status in ('open', 'fixed', 'verified', 'false_positive')),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create index if not exists findings_user_id_idx on public.findings (user_id);
create index if not exists findings_scan_id_idx on public.findings (scan_id);
create index if not exists findings_project_id_idx on public.findings (project_id);

-- ---------------------------------------------------------------------------
-- Row Level Security
-- ---------------------------------------------------------------------------
alter table public.projects enable row level security;
alter table public.scans enable row level security;
alter table public.findings enable row level security;

drop policy if exists "Users can view own projects" on public.projects;
create policy "Users can view own projects"
  on public.projects for select
  to authenticated
  using ((select auth.uid()) = user_id);

drop policy if exists "Users can delete own projects" on public.projects;
create policy "Users can delete own projects"
  on public.projects for delete
  to authenticated
  using ((select auth.uid()) = user_id);

drop policy if exists "Users can view own scans" on public.scans;
create policy "Users can view own scans"
  on public.scans for select
  to authenticated
  using ((select auth.uid()) = user_id);

drop policy if exists "Users can view own findings" on public.findings;
create policy "Users can view own findings"
  on public.findings for select
  to authenticated
  using ((select auth.uid()) = user_id);

-- No insert/update policies: only the backend (service role) writes these tables.

-- Keep findings.updated_at current
create or replace function public.touch_updated_at()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  new.updated_at = now();
  return new;
end;
$$;

drop trigger if exists findings_touch_updated_at on public.findings;
create trigger findings_touch_updated_at
  before update on public.findings
  for each row execute function public.touch_updated_at();
