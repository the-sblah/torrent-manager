-- When a running torrent was first read with no announce working, 0 while
-- one is. Compared with trackers_at, the time of the latest reading.

ALTER TABLE torrents ADD COLUMN announce_failing_since INTEGER NOT NULL DEFAULT 0;
