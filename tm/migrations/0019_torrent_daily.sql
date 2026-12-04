-- One reading per torrent per day, kept as long as the hourly rollups, so
-- upload can be measured over months where the five-minute samples only
-- cover two weeks. Seeded from those samples.

CREATE TABLE torrent_daily (
  instance_id INTEGER NOT NULL,
  infohash    TEXT    NOT NULL,
  day         INTEGER NOT NULL,
  uploaded    INTEGER NOT NULL,
  downloaded  INTEGER NOT NULL,
  PRIMARY KEY (instance_id, infohash, day)
) WITHOUT ROWID;

INSERT INTO torrent_daily (instance_id, infohash, day, uploaded, downloaded)
SELECT instance_id, infohash, (bucket / 86400) * 86400, MAX(uploaded), MAX(downloaded)
FROM torrent_samples
GROUP BY instance_id, infohash, bucket / 86400;
