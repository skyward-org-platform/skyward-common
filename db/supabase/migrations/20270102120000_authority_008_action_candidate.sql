-- 20270102120000_authority_008_action_candidate.sql
--
-- Phase 5 (Authority), step 3: candidate off-site actions, written by
-- `p5-auth candidates` (skyward-seo-pipeline). One row per idea: an external
-- site, our target page and a kind of action. V1 reads one source, link_gap:
-- authority.link_need's prospect pool (quality sites linking to a rival and
-- not to the client). Peec actions and AI-cited sites are later sources and
-- merge into `sources` on the same row.
--
-- Keyed WITHOUT a version on purpose: the same idea keeps one row across runs,
-- so a person's decision on it survives every re-run. first_version is set
-- once; last_seen_version / last_seen_job_id move with each run, so the
-- current set is the rows whose last_seen_version is the newest for the site.
--
-- Measured columns (kind, score, rank, vet_*, excluded_reason, evidence) are
-- the run's and are rewritten each run. Judgement columns (decision,
-- decision_note, decided_by, decided_at, kind_override, target_page_override)
-- are a person's; the run never writes them. tier is filled once and then a
-- person's (1 in-house; 2a/2b/2c partner, strategy doc sections 5 and 7).
-- work_item_id is set when an accepted candidate becomes a pipeline.work_item.
--
-- A failed vet or an exclusion keeps the row with its reason (rank null), so
-- nothing is dropped silently.
--
-- target_url_key follows the P3 join rule (lower case, no scheme, no leading
-- www, no trailing slash, no query). In V1 it is the client's homepage.
--
-- Numbered 008 after authority_007 (link_need); 003 to 006 stay Paul's
-- engine's. Grants follow authority_001. Changelog on update and delete. Apply
-- as postgres; scripts/apply_migrations.py runs this in one transaction, so no
-- BEGIN/COMMIT here.

create table authority.action_candidate (
    candidate_id         uuid primary key default gen_random_uuid(),
    domain_id            bigint not null references meta.site(domain_id)
                             on delete cascade,
    project_id           bigint references meta.projects(project_id),
    external_domain      text not null check (external_domain = lower(external_domain)
                             and external_domain !~ '^https?://' and external_domain !~ '/'),
    target_url_key       text not null check (target_url_key = lower(target_url_key)
                             and target_url_key !~ '^https?://'),
    kind                 text not null check (kind in
                             ('editorial_pitch','resource_inclusion','listicle_inclusion',
                              'listing','pr','community','social','review_profile',
                              'unclassified')),
    kind_rule            text,
    sources              text[] not null check (cardinality(sources) >= 1
                             and sources <@ array['link_gap','peec','ai_cited']::text[]),
    evidence             jsonb not null,
    external_visits      integer check (external_visits is null or external_visits >= 0),
    tier                 text not null check (tier in ('1','2a','2b','2c')),
    effort_hours         numeric(6,2) not null check (effort_hours > 0),
    score                numeric(10,4) not null check (score >= 0),
    score_inputs         jsonb not null,
    rank                 integer check (rank is null or rank >= 1),
    vet_passed           boolean not null,
    vet_reasons          text[] not null default '{}',
    vet_unmeasured       text[] not null default '{}',
    excluded_reason      text,
    first_version        integer not null check (first_version >= 1),
    last_seen_version    integer not null check (last_seen_version >= first_version),
    last_seen_job_id     text not null,
    link_need_version    integer check (link_need_version is null or link_need_version >= 1),
    decision             text not null default 'pending'
                             check (decision in ('pending','accepted','rejected')),
    decision_note        text,
    decided_by           text,
    decided_at           timestamptz,
    kind_override        text check (kind_override is null or kind_override in
                             ('editorial_pitch','resource_inclusion','listicle_inclusion',
                              'listing','pr','community','social','review_profile')),
    target_page_override text,
    work_item_id         text,
    created_at           timestamptz not null default now(),
    updated_at           timestamptz not null default now(),
    constraint action_candidate_natural_key
        unique nulls not distinct (domain_id, project_id, external_domain, target_url_key, kind),
    constraint action_candidate_ranked_only_when_eligible check (
        rank is null or (vet_passed and excluded_reason is null)),
    constraint action_candidate_decided_has_when check (
        decision = 'pending' or decided_at is not null)
);

create index action_candidate_by_site
    on authority.action_candidate (domain_id, last_seen_version desc, rank);

comment on table authority.action_candidate is
    'Phase 5 step 3: candidate off-site actions per site, one row per external site, '
    'target page and kind, written by p5-auth candidates (skyward-seo-pipeline). '
    'Decisions survive re-runs; current rows have the newest last_seen_version.';
comment on column authority.action_candidate.score is
    'effect x confidence / effort: log10 of the site''s US visits, times the share '
    'of the rivals it links to, over effort_hours. score_inputs holds each input.';
comment on column authority.action_candidate.vet_unmeasured is
    'Vet checks the data cannot make (trend, peak, ratio, write-for-us, topical, '
    'anchors, indexed), for a person or the engine before outreach.';

grant select, insert, update, delete on authority.action_candidate to adam, pipeline_bot;
grant select on authority.action_candidate to dashboard_ro;

create trigger log_change after update or delete on authority.action_candidate
    for each row execute function pipeline.log_change();
