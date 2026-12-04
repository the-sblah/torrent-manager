-- Whether each tracker's site and announce hosts answer, probed on a
-- schedule from where tm runs. A probe asks for the root of a host — never
-- an announce path, so no passkey leaves tm. See docs/trackers.md.

CREATE TABLE tracker_probes (
  tracker_id INTEGER NOT NULL REFERENCES trackers(id) ON DELETE CASCADE,
  -- 'site' or 'announce'.
  kind       TEXT    NOT NULL,
  -- scheme://host[:port], as probed.
  target     TEXT    NOT NULL,
  at         INTEGER NOT NULL,
  ok         INTEGER NOT NULL,
  -- The HTTP status; 0 when nothing answered.
  status     INTEGER NOT NULL DEFAULT 0,
  ms         INTEGER NOT NULL DEFAULT 0,
  error      TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX idx_tracker_probes_target ON tracker_probes(tracker_id, target, at);
CREATE INDEX idx_tracker_probes_at ON tracker_probes(at);
