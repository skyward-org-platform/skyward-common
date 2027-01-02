-- 20270102180000_authority_009_action_candidate_key.sql
--
-- authority.action_candidate: one row per external site and target page, not
-- per kind. authority_008 put kind in the natural key, so a rule that
-- reclassified a site (unclassified -> listing) inserted a second row for the
-- same site, and a person's decision on the first row did not carry over: a
-- rejected site came back as pending. The Phase 5 spec's dedupe rule is "one
-- candidate per external site and our target page"; kind is a measured column
-- that a re-run may change, and kind_override is a person's.
--
-- Safe on the live table: every row written so far (BusBank, 605 rows, one
-- run) is already unique per site and page. If any site had two kinds, the
-- add constraint below fails and the transaction rolls back, changing nothing.
--
-- Apply as postgres; scripts/apply_migrations.py runs this in one transaction.

alter table authority.action_candidate
    drop constraint action_candidate_natural_key;

alter table authority.action_candidate
    add constraint action_candidate_natural_key
        unique nulls not distinct (domain_id, project_id, external_domain, target_url_key);

comment on table authority.action_candidate is
    'Phase 5 step 3: candidate off-site actions per site, one row per external site '
    'and target page, written by p5-auth candidates (skyward-seo-pipeline). kind is '
    'measured and may change between runs; decisions survive re-runs. Current rows '
    'have the newest last_seen_version.';
