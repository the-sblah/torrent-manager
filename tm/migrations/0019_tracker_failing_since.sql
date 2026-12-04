-- When Prowlarr first saw the tracker's indexer fail, as it reports it;
-- 0 while the indexer is healthy.

ALTER TABLE trackers ADD COLUMN failing_since INTEGER NOT NULL DEFAULT 0;
