-- The media library on disk, next to the torrents.
--
-- A retired tracker is one that is gone for good: its torrents no longer
-- count as a live copy, and it drops out of WITH / IGNORED / WITHOUT.
--
-- A disk item is one folder of the media library — a film, a season, an
-- album — as the disk scan last saw it. Its files are matched to held
-- torrents by inode: the *arr import and cross-seed both hardlink, so a
-- file still seeded shares its inode with a file of a live torrent. An
-- item with files no live torrent holds gets a release of origin 'disk',
-- which is how it reaches the library. See docs/library.md.

ALTER TABLE trackers ADD COLUMN retired INTEGER NOT NULL DEFAULT 0;

CREATE TABLE disk_items (
  id             INTEGER PRIMARY KEY,
  -- Relative to its root, as the scan found it.
  path           TEXT    NOT NULL UNIQUE,
  subcategory_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
  name           TEXT    NOT NULL,
  title_hint     TEXT    NOT NULL DEFAULT '',
  size           INTEGER NOT NULL DEFAULT 0,
  file_count     INTEGER NOT NULL DEFAULT 0,
  unseeded_size  INTEGER NOT NULL DEFAULT 0,
  unseeded_files INTEGER NOT NULL DEFAULT 0,
  -- Set while the item has unseeded files; the release goes when they do.
  release_id     INTEGER REFERENCES releases(id) ON DELETE SET NULL,
  seen_at        INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX idx_disk_items_release ON disk_items(release_id);

CREATE TABLE disk_scan (
  id          INTEGER PRIMARY KEY CHECK (id = 1),
  started_at  INTEGER NOT NULL DEFAULT 0,
  finished_at INTEGER NOT NULL DEFAULT 0,
  items       INTEGER NOT NULL DEFAULT 0,
  torrents    INTEGER NOT NULL DEFAULT 0,
  missing     INTEGER NOT NULL DEFAULT 0,
  error       TEXT    NOT NULL DEFAULT ''
);
INSERT INTO disk_scan (id) VALUES (1);
