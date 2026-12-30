-- 20261230120000_authority_007_link_need.sql
--
-- Phase 5 (Authority), step 2: how many quality links a site needs, one row
-- per run of `p5-auth need-run` (skyward-seo-pipeline). The formula is Paul's
-- skill v2 step 1:
--
--     links needed = quality gap + (rival pace - our pace) x months
--
-- per rival, at 12 and 24 months. A quality link is a live linking site with
-- at least one followed link, spam score under 40 and 1,000+ estimated US
-- organic visits a month (the same rule authority.placement.quality encodes).
--
-- Numbered 007 because Paul's authority engine (prototype, not yet merged)
-- carries authority_003 to authority_006; this file does not depend on them.
--
-- Grain: one row per run, keyed (domain_id, project_id, version) like
-- tsa.target. version counts per site and project, as runs.version does for
-- module phase_5_need. job_id is that run's job_id in SEOPipeline<Env>.runs.
--
-- The per-subject numbers are jsonb, keyed by domain, because their shape is
-- the formula's output and the dashboard reads them whole:
--   stats      {domain: {live, quality, pace, visits, new_12m_all, new_12m_quality}}
--   needed     {rival: {gap, pace_gap, "12": n, "24": n}}
--   pins       {domain: {job_id, pulled_at, pulled_now}}: the DataForSEO pull
--              each subject was read from (CLAUDE.md, dated measurements)
--   settings   {min_traffic, spam_max, pace_months, horizons, match_ratio}
--   prospect_pool  [{site, visits, rivals, rival_count}], ranked: quality
--              sites linking to a rival and not to the client. Step 3 reads it.
--
-- agreed_target is a signed link count when the SOW carries one; with it the
-- dashboard shows "Target {agreed} / Recommended {formula}" (skill v2 rule 3).
--
-- Grants follow authority_001. Changelog on update and delete. Apply as
-- postgres; scripts/apply_migrations.py runs this in one transaction, so no
-- BEGIN/COMMIT here.

create table authority.link_need (
    link_need_id        uuid primary key default gen_random_uuid(),
    domain_id           bigint not null references meta.site(domain_id)
                            on delete cascade,
    project_id          bigint references meta.projects(project_id),
    version             integer not null check (version >= 1),
    job_id              text not null,
    client              text not null check (client = lower(client)),
    rivals              text[] not null check (cardinality(rivals) >= 1),
    pins                jsonb not null,
    traffic_job_ids     text[] not null default '{}',
    settings            jsonb not null,
    stats               jsonb not null,
    needed              jsonb not null,
    links_not_the_gap   text[] not null default '{}',
    recommended_rival   text,
    recommended_monthly integer not null check (recommended_monthly >= 0),
    agreed_target       integer check (agreed_target is null or agreed_target >= 0),
    prospect_pool       jsonb not null default '[]',
    prospect_pool_sites integer not null default 0 check (prospect_pool_sites >= 0),
    cost_usd            numeric(10,4) check (cost_usd is null or cost_usd >= 0),
    notes               text,
    created_at          timestamptz not null default now(),
    updated_at          timestamptz not null default now(),
    constraint link_need_natural_key
        unique nulls not distinct (domain_id, project_id, version),
    constraint link_need_recommended_rival_is_a_rival check (
        recommended_rival is null or recommended_rival = any (rivals))
);

create index link_need_by_site on authority.link_need (domain_id, version desc);

comment on table authority.link_need is
    'Phase 5 step 2: quality links needed against each rival, one row per '
    'p5-auth need-run (skyward-seo-pipeline). Newest version per site wins.';
comment on column authority.link_need.recommended_monthly is
    'Quality links a month: the pace of the nearest rival that out-earns the '
    'client, skipping rivals where links are not the gap. 0 when none applies.';
comment on column authority.link_need.pins is
    'The DataForSEO referring-domains job each subject was read from, with its '
    'pull time. A re-read of this row''s numbers uses exactly these jobs.';

grant select, insert, update, delete on authority.link_need to adam, pipeline_bot;
grant select on authority.link_need to dashboard_ro;

create trigger log_change after update or delete on authority.link_need
    for each row execute function pipeline.log_change();
