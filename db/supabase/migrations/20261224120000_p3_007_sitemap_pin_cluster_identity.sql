-- 20261224120000_p3_007_sitemap_pin_cluster_identity.sql
--
-- What a sitemap pin needs to find its cluster again in a later build.
-- A pin saved only the cluster's number and name, and the build carried it
-- by name: on InSoFast (2026-12-23) 43 of its pins would have been dropped
-- from sitemap v38, because a split or rename had changed a cluster's name,
-- or two pins carried by name onto one cluster.
--
-- cluster_job_id: the clustering run the pin was made against. While the
--   lane's current build comes from that run, cluster ids are stable, so the
--   build takes the pin's cluster by its number.
-- cluster_keywords: the cluster's member keywords when the pin was saved.
--   After a re-cluster renumbers the clusters, the build finds the pin's
--   cluster by these, as it already does for reviews.
--
-- Both are nullable: a pin saved before this migration keeps carrying by
-- name, as it does today, until it is saved again.
--
-- Apply as postgres from skyward-common's .env, with Adam's OK.

alter table p3.sitemap_pin add column if not exists cluster_job_id text;
alter table p3.sitemap_pin add column if not exists cluster_keywords jsonb;

comment on column p3.sitemap_pin.cluster_job_id is 'The clustering run (keyword_analysis cluster job_id) the pin was made against. While the lane''s build comes from this run, the pin''s cluster_id is taken as is.';
comment on column p3.sitemap_pin.cluster_keywords is 'The pinned cluster''s member keywords when the pin was saved (JSON array). After a re-cluster, the build finds the pin''s cluster by these.';
