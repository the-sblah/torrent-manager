-- A torrent attributed to one of your trackers that also announces to a
-- host belonging to none of them: a public tracker on a private release.

ALTER TABLE torrents ADD COLUMN public_trackers INTEGER NOT NULL DEFAULT 0;

UPDATE torrents SET public_trackers = 1
WHERE tracker_id IS NOT NULL
  AND EXISTS (
    SELECT 1 FROM torrent_trackers tt
    WHERE tt.instance_id = torrents.instance_id
      AND tt.infohash = torrents.infohash
      AND tt.host <> ''
      AND tt.host NOT IN (SELECT host FROM tracker_hosts)
  );
