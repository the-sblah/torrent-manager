# Data model

SQLite, WAL mode, one file (default `./tm.db`), reached through the standard library's
`sqlite3` wrapped by `aiosqlite`. That links the *system* libsqlite3, so FTS5 has to be
present for search to work; `tm doctor` checks.

Two categories of data live here, and the distinction matters:

- **Mirror** (`torrents`, `torrent_trackers`, instance totals) — a cache of what the
  instances report. Deletable and rebuildable.
- **Owned** (`instances`, `trackers`, `policies`, `audit_log`, `torrent_samples`,
  `notes`, `user`) — state that exists nowhere else. This is what backups are for.

## Schema

`migrations/*.sql` is authoritative; the listing below is the same schema with the
reasoning written in. Column defaults and `NOT NULL` details are abridged — run
`tm migrate --dry-run` against an empty database to see exactly what is created.

```sql
-- ── Owned: configuration managed through the UI ──────────────────────────────

CREATE TABLE instances (
  id              INTEGER PRIMARY KEY,
  name            TEXT    NOT NULL UNIQUE,
  base_url        TEXT    NOT NULL,          -- e.g. https://seedbox.example:8080
  username        TEXT    NOT NULL,
  password_enc    BLOB    NOT NULL,          -- see configuration.md § Secrets
  enabled         INTEGER NOT NULL DEFAULT 1,
  poll_interval_s INTEGER NOT NULL DEFAULT 0,  -- 0 follows poll.interval
  allowed_paths   TEXT    NOT NULL DEFAULT '[]',  -- JSON array of save-path prefixes
  tls_skip_verify INTEGER NOT NULL DEFAULT 0,
  -- runtime status, updated by the poller
  state           TEXT    NOT NULL DEFAULT 'unknown', -- ok | unreachable | unauthorised
  last_error      TEXT,
  last_ok_at      INTEGER,                   -- unix seconds
  api_version     TEXT,                      -- probed; drives endpoint naming
  app_version     TEXT,
  created_at      INTEGER NOT NULL,
  updated_at      INTEGER NOT NULL
);

CREATE TABLE prowlarr (                      -- single row, id = 1
  id           INTEGER PRIMARY KEY CHECK (id = 1),
  base_url     TEXT    NOT NULL,
  api_key_enc  BLOB    NOT NULL,
  enabled      INTEGER NOT NULL DEFAULT 1,
  last_sync_at INTEGER,
  last_error   TEXT
);

CREATE TABLE trackers (
  id              INTEGER PRIMARY KEY,
  slug            TEXT    NOT NULL UNIQUE,   -- stable local key, e.g. "example-hd"
  name            TEXT    NOT NULL,
  site_url        TEXT,
  prowlarr_id     INTEGER,                   -- Prowlarr indexer id, if synced
  prowlarr_synced INTEGER NOT NULL DEFAULT 0,
  created_at      INTEGER NOT NULL
);

-- Announce hosts are how a torrent is attributed to a tracker. Many hosts per tracker
-- (announce.example.org, tracker.example.org, a passkey-per-host CDN, …).
CREATE TABLE tracker_hosts (
  tracker_id INTEGER NOT NULL REFERENCES trackers(id) ON DELETE CASCADE,
  host       TEXT    NOT NULL,               -- lowercased hostname, no port
  PRIMARY KEY (host)                         -- a host belongs to exactly one tracker
);

CREATE TABLE tracker_policies (              -- one row per tracker; see trackers.md
  tracker_id        INTEGER PRIMARY KEY REFERENCES trackers(id) ON DELETE CASCADE,
  min_seed_time_s   INTEGER,                 -- NULL = no obligation
  min_ratio         REAL,
  hnr_window_s      INTEGER,                 -- grace period after add
  target_ratio      REAL,                    -- aspiration, not obligation
  max_active        INTEGER,
  -- Ratio and seed time are alternatives by default, which is how nearly
  -- every tracker phrases it. This is for the rare one that means both.
  require_both      INTEGER NOT NULL DEFAULT 0,
  notes             TEXT
);

CREATE TABLE tracker_categories (            -- from Prowlarr indexer capabilities
  tracker_id  INTEGER NOT NULL REFERENCES trackers(id) ON DELETE CASCADE,
  cat_id      INTEGER NOT NULL,              -- tracker-native id
  newznab_id  INTEGER,                       -- normalised (2000 Movies, 5000 TV, …)
  name        TEXT    NOT NULL,
  parent_id   INTEGER,
  PRIMARY KEY (tracker_id, cat_id)
);

-- ── Mirror: rebuilt from the instances ───────────────────────────────────────

CREATE TABLE torrents (
  instance_id   INTEGER NOT NULL REFERENCES instances(id) ON DELETE CASCADE,
  infohash      TEXT    NOT NULL,            -- v1 hash, lowercase hex
  infohash_v2   TEXT,
  name          TEXT    NOT NULL,
  size          INTEGER NOT NULL,
  progress      REAL    NOT NULL,
  state         TEXT    NOT NULL,            -- qBittorrent state string, verbatim
  -- The coarse bucket, stored rather than derived: filtering and sorting
  -- 100k rows by it must not run a CASE expression per row.
  state_group   TEXT    NOT NULL,            -- downloading|seeding|paused|checking|errored
  dl_speed      INTEGER NOT NULL DEFAULT 0,
  up_speed      INTEGER NOT NULL DEFAULT 0,
  downloaded    INTEGER NOT NULL DEFAULT 0,
  uploaded      INTEGER NOT NULL DEFAULT 0,
  ratio         REAL    NOT NULL DEFAULT 0,
  eta_s         INTEGER,
  added_on      INTEGER NOT NULL,
  completion_on INTEGER,
  seeding_time_s INTEGER NOT NULL DEFAULT 0,
  category      TEXT    NOT NULL DEFAULT '',
  tags          TEXT    NOT NULL DEFAULT '', -- comma-separated, as qBittorrent gives it
  save_path     TEXT    NOT NULL DEFAULT '',
  tracker_id    INTEGER REFERENCES trackers(id) ON DELETE SET NULL,
  tracker_msg   TEXT,                        -- e.g. "unregistered torrent"
  -- Matched from tracker_msg against the usual phrasings; the message is
  -- always shown verbatim alongside, because the heuristic can be wrong.
  unregistered  INTEGER NOT NULL DEFAULT 0,
  -- derived by internal/policy, refreshed on change
  risk          TEXT    NOT NULL DEFAULT 'none', -- none | watch | at_risk | breached
  risk_reason   TEXT,
  stale         INTEGER NOT NULL DEFAULT 0,  -- 1 when its instance is unreachable
  -- When the announce list was last fetched. The poller works through the
  -- oldest of these on its slow cadence, since each needs its own request.
  trackers_at   INTEGER NOT NULL DEFAULT 0,
  first_seen_at INTEGER NOT NULL,
  updated_at    INTEGER NOT NULL,
  PRIMARY KEY (instance_id, infohash)
);

CREATE INDEX idx_torrents_infohash   ON torrents(infohash);          -- cross-seed lookup
CREATE INDEX idx_torrents_tracker    ON torrents(tracker_id, risk);
CREATE INDEX idx_torrents_state      ON torrents(state_group);
CREATE INDEX idx_torrents_updated    ON torrents(updated_at);
CREATE INDEX idx_torrents_ratio      ON torrents(ratio);
CREATE INDEX idx_torrents_added      ON torrents(added_on);
CREATE INDEX idx_torrents_size       ON torrents(size);   -- cross-seed candidates
CREATE INDEX idx_torrents_trackers_at ON torrents(trackers_at);

-- A torrent may announce to several trackers; tracker_id above is the primary
-- attribution (first working announce). This table keeps the full picture.
CREATE TABLE torrent_trackers (
  instance_id INTEGER NOT NULL,
  infohash    TEXT    NOT NULL,
  url         TEXT    NOT NULL,
  host        TEXT    NOT NULL,
  status      INTEGER NOT NULL,              -- qBittorrent tracker status enum
  msg         TEXT,
  PRIMARY KEY (instance_id, infohash, url),
  FOREIGN KEY (instance_id, infohash) REFERENCES torrents(instance_id, infohash)
    ON DELETE CASCADE
);

-- Full-text search over torrent names, kept in sync by triggers on
-- INSERT, DELETE and UPDATE OF name. It carries its own copy of the name
-- rather than using content='torrents': an external-content table has to
-- be rebuilt whenever the base table is written outside the triggers, and
-- the poller writes it constantly.
CREATE VIRTUAL TABLE torrents_fts USING fts5(
  name, instance_id UNINDEXED, infohash UNINDEXED, tokenize='unicode61'
);

-- ── Owned: history and audit ─────────────────────────────────────────────────

-- Coarse time series for graphs. A torrent has a row for a bucket only if it
-- differs from its row before; an empty infohash marks each bucket in which the
-- instance was sampled. Read it through Store.samples, which fills the gaps.
CREATE TABLE torrent_samples (
  instance_id INTEGER NOT NULL,
  infohash    TEXT    NOT NULL,
  bucket      INTEGER NOT NULL,              -- unix seconds, floor to 5 minutes
  uploaded    INTEGER NOT NULL,
  downloaded  INTEGER NOT NULL,
  ratio       REAL    NOT NULL,
  up_speed    INTEGER NOT NULL,
  PRIMARY KEY (instance_id, infohash, bucket)
) WITHOUT ROWID;

-- Per-instance and per-tracker rollups, hourly. Cheap to keep for years.
CREATE TABLE rollup_hourly (
  scope       TEXT    NOT NULL,              -- 'instance' | 'tracker'
  scope_id    INTEGER NOT NULL,
  hour        INTEGER NOT NULL,
  torrents    INTEGER NOT NULL,
  size        INTEGER NOT NULL,
  uploaded    INTEGER NOT NULL,
  downloaded  INTEGER NOT NULL,
  PRIMARY KEY (scope, scope_id, hour)
) WITHOUT ROWID;

CREATE TABLE audit_log (
  id          INTEGER PRIMARY KEY,
  at          INTEGER NOT NULL,
  actor       TEXT    NOT NULL,              -- 'ui' | 'cli' | 'system'
  action      TEXT    NOT NULL,              -- 'delete' | 'add' | 'set_category' | …
  instance_id INTEGER,
  targets     TEXT    NOT NULL,              -- JSON array of infohashes
  params      TEXT,                          -- JSON, secrets redacted
  outcome     TEXT    NOT NULL,              -- 'ok' | 'partial' | 'error'
  detail      TEXT,
  duration_ms INTEGER
);
CREATE INDEX idx_audit_at ON audit_log(at DESC);

CREATE TABLE notes (                         -- operator annotations, purely local
  instance_id INTEGER NOT NULL,
  infohash    TEXT    NOT NULL,
  body        TEXT    NOT NULL,
  updated_at  INTEGER NOT NULL,
  PRIMARY KEY (instance_id, infohash)
);

-- ── Owned: auth ──────────────────────────────────────────────────────────────

CREATE TABLE app_user (                      -- single row, id = 1
  id            INTEGER PRIMARY KEY CHECK (id = 1),
  username      TEXT    NOT NULL,
  password_hash TEXT    NOT NULL,            -- argon2id, encoded string form
  updated_at    INTEGER NOT NULL
);

CREATE TABLE sessions (
  token_hash  BLOB    PRIMARY KEY,           -- sha256 of the cookie value
  created_at  INTEGER NOT NULL,
  -- Refreshed at most once a minute: every authenticated request would
  -- otherwise contend for the single writer.
  last_used   INTEGER NOT NULL,
  expires_at  INTEGER NOT NULL,
  user_agent  TEXT,
  ip          TEXT
);
CREATE INDEX idx_sessions_expiry ON sessions(expires_at);

-- ── Owned: content identity ──────────────────────────────────────────────

-- Keyed by infohash, not by (instance_id, infohash). The infohash *is* the
-- hash of the info dictionary, so the file layout and the piece hashes are
-- functions of it: two instances holding the same torrent export
-- byte-identical metadata, and keying per copy would redo the work once per
-- copy. It also outlives the mirror, which deletes rows whenever a torrent
-- leaves an instance. See content.md.
CREATE TABLE torrent_content (
  infohash     TEXT    PRIMARY KEY,
  status       TEXT    NOT NULL DEFAULT 'ok',  -- ok | retry | unsupported
  algo         INTEGER NOT NULL DEFAULT 0,     -- key algorithm version
  layout_key   TEXT    NOT NULL DEFAULT '',    -- groups: sorted file sizes
  loose_key    TEXT    NOT NULL DEFAULT '',    -- suggests: shape only
  piece_digest TEXT    NOT NULL DEFAULT '',    -- verifies: piece hashes
  piece_length INTEGER NOT NULL DEFAULT 0,
  file_count   INTEGER NOT NULL DEFAULT 0,
  content_size INTEGER NOT NULL DEFAULT 0,     -- from the .torrent, not torrents.size
  private      INTEGER NOT NULL DEFAULT 0,
  base_name    TEXT    NOT NULL DEFAULT '',
  attempts        INTEGER NOT NULL DEFAULT 0,
  last_error      TEXT    NOT NULL DEFAULT '',
  scanned_at      INTEGER NOT NULL DEFAULT 0,
  next_attempt_at INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX idx_content_layout ON torrent_content(layout_key);
CREATE INDEX idx_content_loose  ON torrent_content(loose_key);
CREATE INDEX idx_content_retry  ON torrent_content(status, next_attempt_at);

-- The scan's cursor and pause flag. Persisted because a restart must resume
-- rather than re-export everything, and because `tm content pause` runs in
-- a different process from `tm serve` — they share only this file.
CREATE TABLE content_scan (
  id            INTEGER PRIMARY KEY CHECK (id = 1),
  cursor        TEXT    NOT NULL DEFAULT '',
  paused        INTEGER NOT NULL DEFAULT 0,
  sweep         INTEGER NOT NULL DEFAULT 0,
  sweep_started INTEGER NOT NULL DEFAULT 0,
  last_run_at   INTEGER NOT NULL DEFAULT 0,
  scanned_total INTEGER NOT NULL DEFAULT 0,
  updated_at    INTEGER NOT NULL DEFAULT 0
);

-- ── Owned: preparing uploads ─────────────────────────────────────────────

-- Each tracker's upload rules. Data, not code: a new tracker is a form to
-- fill in rather than a release to cut. Nothing here logs into anything.
CREATE TABLE tracker_uploads (
  tracker_id       INTEGER PRIMARY KEY REFERENCES trackers(id) ON DELETE CASCADE,
  enabled          INTEGER NOT NULL DEFAULT 1,
  title_format     TEXT    NOT NULL DEFAULT '',  -- Jinja2 template; blank = built-in
  description      TEXT    NOT NULL DEFAULT '',  -- Jinja2 template producing BBCode
  source_flag      TEXT    NOT NULL DEFAULT '',  -- info.source; changes the infohash
  set_private      INTEGER NOT NULL DEFAULT 1,
  announce_enc     BLOB,                         -- encrypted: it carries a passkey
  min_description  INTEGER NOT NULL DEFAULT 0,
  default_category INTEGER NOT NULL DEFAULT 0,
  upload_url       TEXT    NOT NULL DEFAULT '',
  rules            TEXT    NOT NULL DEFAULT '',
  updated_at       INTEGER NOT NULL
);

-- What you typed about a release last time. Keyed by content rather than
-- by tracker: mediainfo and screenshots describe the release, so the
-- second upload of it elsewhere should not ask again.
CREATE TABLE content_drafts (
  layout_key  TEXT PRIMARY KEY,
  title       TEXT NOT NULL DEFAULT '',
  mediainfo   TEXT NOT NULL DEFAULT '',
  nfo         TEXT NOT NULL DEFAULT '',
  screenshots TEXT NOT NULL DEFAULT '',
  notes       TEXT NOT NULL DEFAULT '',
  updated_at  INTEGER NOT NULL
);

CREATE TABLE schema_version (version INTEGER NOT NULL);
```

### Tracker sites

Your account on a tracker's website, and what was read there. See
[trackers.md](trackers.md#your-account-on-the-site).

| Table | Holds |
| --- | --- |
| `tracker_accounts` | Your account on a tracker's site: whether it goes through FlareSolverr; the custom engine's recipe (JSON, no secret); engine (`gazelle`, `unit3d`, `xbtit`, `mam`, `custom` — checked by the store since 0014), site, how to log in, username; the secret and the login's session sealed like an instance password. |
| `tracker_stats` | Every reading from a tracker's site; a figure the site does not show is NULL. |
| `site_identity` | One row: the common User-Agent, Accept-Language and extra headers sent to tracker sites, none being tm's own; and FlareSolverr's address. A tracker account's `identity` (JSON, since 0016) replaces it for that site; '' uses it. |

### Cross-seed

See [cross-seed.md](cross-seed.md).

| Table | Holds |
| --- | --- |
| `cross_seed_settings` | One row: what is added unasked, partial matching, pacing, labels. |
| `cross_seed_runs` | A run: its trackers and filters (JSON), its state — a row, so `tm cross-seed pause` reaches a run inside `tm serve` — its place and counts. |
| `cross_seed_run_sources` | What a run looks at, listed when it starts, one row per content in order, with what became of it. |
| `cross_seed_searches` | When a content was last searched on a tracker, for the re-search window. |
| `cross_seed_matches` | A release compared with what is held: kind, state, evidence (the file mapping, what is missing, the links made, as JSON), and its `.torrent` sealed like a password — it carries a passkey — dropped once seeding. |
| `ssh_identity` | One row: tm's SSH key, the private half sealed. |

`instances` gains the SSH columns (0018): host, port, user, the recorded host key, path
mappings, data folders and the link folder.

### The library

Owned data: it exists nowhere else. See [library.md](library.md) for what it means.

| Table | Holds |
| --- | --- |
| `categories` | Two levels: `parent_id` NULL for a top-level category. A subcategory has a `kind`; a top-level one must not. Triggers refuse a third level. |
| `category_qbit` | qBittorrent category names per subcategory — one primary, any aliases. A name maps to one subcategory. |
| `works` | One title in one subcategory. `locked` once edited by hand. TMDB id, state, overview and poster path. Triggers refuse a top-level `subcategory_id`. |
| `work_aliases` | Every key a work answers to, so renamed and merged titles keep catching releases. |
| `work_ignores` | Per-title tracker overrides, either direction. |
| `tracker_subcategories` | Each tracker's answer per subcategory: `allowed` or `ignored`; no row is *unset*. Triggers refuse a top-level category. Replaced `category_ignores` in 0008. |
| `releases` | One upload. `work_id` NULL is Unsorted; `placed_by` records who filed it (manual > legacy > qbit). A release's subcategory is its work's, not stored twice. |
| `release_hashes` | Every infohash known for a release. Held presence is read live by joining these onto `torrents`. |
| `release_presence` | Presence known from an import, with the page and the date it was seen. |
| `disk_items` | One folder of the media library as the last disk scan saw it, with its unseeded files and the `disk` release standing for them. |
| `disk_scan` | The last disk scan: when, how much, and its error. |
| `release_texts` | Descriptions and NFOs carried over from an import. |
| `tmdb` | The TMDB key, sealed like an instance password, and the language. |
| `image_domains` | Sites a presentation may load images from (`allowed`) or never (`blocked`); a site covers its subdomains. |
| `tmdb_candidates` | Search results that were not a confident match, awaiting a pick. |

## Notes on specific decisions

**`(instance_id, infohash)` as the torrent key.** The same infohash legitimately exists
on several instances; that is cross-seeding, not a duplicate. Making the pair the primary
key means `SELECT … GROUP BY infohash HAVING COUNT(*) > 1` *is* the cross-seed report,
with no extra bookkeeping.

**Search is FTS5 for words, LIKE for fragments.** A query of three characters or more
becomes a prefix match per token against `torrents_fts`; anything shorter falls back to
`name LIKE '%q%'`, because a two-character prefix match is not what someone typing "ub"
means. Tokens are quoted before they reach FTS5, so punctuation in release names cannot
become query syntax.

**qBittorrent state strings stored verbatim.** `state` keeps values like
`stalledUP`, `pausedDL`, `checkingUP`, `missingFiles` exactly as received rather than
mapping to a local enum. Mapping loses information, and new qBittorrent releases add
states. The UI groups them for display; the database keeps the truth.

**`tags` as a comma-separated string.** This mirrors qBittorrent's own representation.
A normalised join table would be cleaner in the abstract, but every write would have to
round-trip through the string form anyway, and the only query that needs it
(`tags LIKE '%,x,%'`) is fast enough against a 100k-row table.

**No file lists are stored.** A 10k-file pack would dwarf the rest of the database, and
the only consumer that needs paths — preparing an upload — needs them for one torrent at
a time and can re-export that one. What is stored is the *digest* of the layout, which is
32 bytes regardless of the file count.

**Soft delete, then hard delete.** A torrent that vanishes from an instance is removed
from `torrents` immediately but its `audit_log` rows and `torrent_samples` survive, so
"what happened to that release" remains answerable. `torrent_samples` for a gone torrent
are pruned after the retention window like any other, its last point with the audit log.

**The speeds, transferred bytes, ratio, progress and `state` in `torrents` may be five
minutes old, the ETA and seeding time an hour.** The running server holds the newest in
memory to spare the disk, and its own reads include them. `state_group` is always current.
See [architecture.md](architecture.md#what-waits-before-it-is-written).

**Primary tracker attribution is cached, not joined at query time.** `torrents.tracker_id`
is resolved once (announce host → `tracker_hosts` → tracker) and stored, because sorting
and filtering 100k rows by tracker must not require a per-row URL parse.

## Retention

| Table | Default retention | Mechanism |
| --- | --- | --- |
| `torrent_samples` | 14 days at 5-minute resolution | nightly `DELETE` by bucket, except the point of each torrent that still holds |
| `rollup_hourly` | 2 years | nightly `DELETE` by hour |
| `audit_log` | 1 year | nightly `DELETE` by `at` |
| `sessions` | on expiry | nightly `DELETE` by `expires_at` |
| `torrent_content` | while any instance holds the hash | nightly `DELETE` of orphans |
| `content_drafts` | while the content is still grouped | nightly `DELETE` of orphans |

A single maintenance task runs the prune pass plus `PRAGMA incremental_vacuum` and
`PRAGMA optimize` once a day, at a configurable hour. All windows are configurable; the
defaults are chosen so a 10k-torrent, 5-instance deployment stays comfortably under a
few hundred megabytes.

## Migrations

Numbered, forward-only SQL files in `tm/migrations/`, shipped as package data:

```
migrations/0001_init.sql
migrations/0002_fts.sql
migrations/0003_torrent_size_index.sql
migrations/0004_content_identity.sql
migrations/0005_upload_templates.sql
migrations/0006_library.sql
migrations/0007_library_identity.sql
…
migrations/0019_library_disk.sql
```

A migration, once released, is never edited: a database already at that version would
never see the change. 0007 exists for that reason — it adds what 0006 turned out to lack
(a season range, a title hint, work aliases) rather than rewriting 0006.

On startup the store reads `schema_version`, applies every higher-numbered file in one
transaction each, and refuses to start if the file set is older than the recorded
version (that means a downgrade, and silently proceeding would corrupt data). No
down-migrations: recovery is restoring a backup — see below.

`tm migrate` applies them without starting the server; `tm migrate --status` prints
current and available versions.

## Backups

```console
$ tm backup                          # → tm-backup-<time>.tar.gz
$ tm backup -f /backups/tm.tar.gz --no-posters
$ tm restore /backups/tm.tar.gz [--force]
```

An archive holds a snapshot of the database, taken with SQLite's online backup, and
the TMDB poster cache (`tm-posters/`). It is safe while `tm serve` runs. **Do not copy
`tm.db` by hand while it is open**: in WAL mode the newest writes are in `tm.db-wal`,
and a copy of the main file alone can be missing them or fail its integrity check. The
snapshot is checked before it is archived, and its checksum is in the archive's
`manifest.json`.

**The encryption key is not included** unless you pass `--include-key`. The key is what
keeps the instance passwords, the Prowlarr and TMDB keys and the tracker announce URLs in
the database unreadable, so an archive holding both is as good as holding those in the
clear. Back the key up separately — `tm.db.key` beside the database, or wherever
`security.secret_key_file` points. `--include-key` is for moving a whole setup to
another machine, and makes the archive itself a secret. Archives are written `0600`
either way.

`tm restore` checks the archive — its format, the layout, the database's checksum —
before it writes anything, refuses to replace an existing database or key without
`--force`, removes a stale `-wal` so it is not replayed onto the restored file, and
extracts only the files the manifest describes. Stop `tm serve` first: the database is
replaced underneath anything that has it open. The configuration file is not part of a
backup; it is yours, and may hold secrets inline.

