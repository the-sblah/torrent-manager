-- A reading typed in by hand rather than read from the site: the base a
-- ratio estimate starts from.

ALTER TABLE tracker_stats ADD COLUMN manual INTEGER NOT NULL DEFAULT 0;
