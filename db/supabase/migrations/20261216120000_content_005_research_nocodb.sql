-- NocoDB read access to page research files.
-- Applied to skyward-ops via the SQL Editor on 2026-12-16 (with a password set there).
-- The role's password is never stored in this repository: set or rotate it with
--   alter role nocodb_research_ro password '<secret>';
-- NocoDB connects through the Supabase session pooler as
-- nocodb_research_ro.<project_ref>, schema content, SSL required.

create view content.research_latest as
with latest_run as (
    select distinct on (domain_id, country_code, url_key) *
    from content.research_run
    order by domain_id, country_code, url_key, run_number desc
)
select distinct on (r.run_id, f.relative_path)
    d.domain,
    r.url,
    r.run_number,
    r.sitemap_version,
    f.relative_path,
    f.upload_version,
    f.body,
    f.created_at as uploaded_at,
    w.name       as uploaded_by,
    r.run_id
from latest_run r
join content.research_file f on f.run_id = r.run_id
join meta.domains d          on d.domain_id = r.domain_id
join content.writer w        on w.writer_id = f.writer_id
order by r.run_id, f.relative_path, f.upload_version desc;
comment on view content.research_latest is
    'Newest version of each research file in the latest run of each page. For NocoDB.';

do $$
begin
    if not exists (select 1 from pg_roles where rolname = 'nocodb_research_ro') then
        create role nocodb_research_ro with login;
    end if;
end
$$;
alter role nocodb_research_ro set default_transaction_read_only = on;
grant usage on schema content to nocodb_research_ro;
grant select on content.research_run, content.research_file, content.research_latest
    to nocodb_research_ro;
