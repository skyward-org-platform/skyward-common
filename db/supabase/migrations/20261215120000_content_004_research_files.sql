-- Page research runs and their local Markdown/HTML artifacts.
-- Apply only through the approved Supabase migration process.

create table content.research_run (
    run_id          uuid primary key default gen_random_uuid(),
    domain_id       bigint not null references meta.site(domain_id),
    country_code    integer not null,
    url_key         text not null,
    url             text not null,
    sitemap_version integer not null,
    run_number      integer not null check (run_number > 0),
    writer_id       bigint not null references content.writer(writer_id),
    created_at      timestamptz not null default now(),
    constraint research_run_page_version unique
        (domain_id, country_code, url_key, run_number)
);
create index research_run_page on content.research_run
    (domain_id, country_code, url_key, run_number desc);
comment on table content.research_run is
    'One MCP-assigned ID per page workflow run, pinned to its approved sitemap version.';

create table content.research_file (
    file_id       uuid primary key default gen_random_uuid(),
    run_id        uuid not null references content.research_run(run_id),
    relative_path text not null,
    upload_version integer not null check (upload_version > 0),
    body          text not null check (length(body) > 0),
    body_sha256   text not null,
    writer_id     bigint not null references content.writer(writer_id),
    created_at    timestamptz not null default now(),
    constraint research_file_upload_version unique
        (run_id, relative_path, upload_version)
);
create index research_file_run on content.research_file
    (run_id, relative_path, upload_version desc);
comment on table content.research_file is
    'Append-only Markdown/HTML page research files. New uploads never overwrite prior versions.';

grant select, insert on content.research_run, content.research_file to content_mcp;
