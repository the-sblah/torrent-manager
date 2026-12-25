# HTTP API

JSON over HTTP, served from the same origin as the UI under `/api/v1`. It is a private
API for this frontend, not a public contract — but it is documented, stable within a
minor version, and usable from `curl`.

## Conventions

- Request and response bodies are `application/json; charset=utf-8`, except
  `POST /api/v1/torrents` which accepts `multipart/form-data` for `.torrent` uploads.
- Timestamps are unix seconds (integers). Sizes are bytes. Speeds are bytes/second.
  Durations in request bodies are seconds.
- A torrent is addressed as `{"instance": <id>, "hash": "<infohash>"}`. Bare hashes are
  never accepted for writes — the same hash can exist on several instances, and guessing
  which one the caller meant is how data gets deleted from the wrong box.
- Mutating requests require the session cookie **and** a matching `X-CSRF-Token` header
  (double-submit against a `tm_csrf` cookie).
- `Idempotency-Key` is honoured on `POST /torrents` and `POST /torrents/actions`;
  a repeat within 10 minutes returns the original response instead of acting twice.

### Errors

```json
{ "error": { "code": "instance_unreachable",
             "message": "seedbox-nl: dial tcp 10.0.0.5:8080: connect: connection refused",
             "details": { "instance": 3 } } }
```

| Code | HTTP | Meaning |
| --- | --- | --- |
| `unauthenticated` | 401 | No or expired session |
| `csrf` | 403 | Missing/mismatched CSRF token |
| `not_found` | 404 | Unknown torrent, instance or tracker |
| `validation` | 422 | Malformed body, unknown field, out-of-range value |
| `confirmation_required` | 422 | Destructive action without `"confirm": true` |
| `path_not_allowed` | 422 | Target save path outside the instance's allowed prefixes |
| `instance_unreachable` | 502 | The instance failed to respond |
| `duplicate` | 409 | An instance or tracker with that name already exists |
| `rate_limited` | 429 | Login throttle |
| `prowlarr_not_configured` | 503 | Search was called with no Prowlarr set up |
| `partial` | 207 | Multi-instance action partially succeeded (body lists both sides) |

Every failure uses this envelope, including a body that fails validation before a
handler runs. The code and the HTTP status are the contract; the message is prose and
may be reworded.

> **Changed from the Go build.** Three deliberate differences, each verified by
> `python -m tools.parity`:
>
> - An unmatched `/api/` path answers with the envelope above. The Go build fell through
>   to the static handler and returned `404 page not found` as plain text.
> - `not_found` and `validation` messages name what was missing or wrong rather than
>   saying `not found`. The codes and statuses are identical.
> - `GET /api/v1/overview` carries `app.runtime` in place of `app.go_version`.

## Auth

```http
POST   /api/v1/auth/login     {"username": "...", "password": "..."}  → sets tm_session
POST   /api/v1/auth/logout                                            → clears it
GET    /api/v1/auth/session                                           → {"username","expires_at"}
GET    /api/v1/auth/status                                            → {"account_configured"}
POST   /api/v1/auth/password  {"current": "...", "new": "..."}
```

`auth/status` is unauthenticated and says only whether an account exists at all, so a
fresh install shows a setup hint instead of a form nothing can satisfy.

Login is rate-limited per IP (`security.login_rate_limit`) and its failures are logged at
`warn` with the source address. Success rotates the session token.

## Torrents

### `GET /api/v1/torrents`

The main read. Server-side filtering, sorting and pagination — the browser never receives
100k rows.

| Parameter | Example | Notes |
| --- | --- | --- |
| `q` | `q=ubuntu+24.04` | FTS5 match on name |
| `instance` | `instance=1,4` | Repeatable or comma-separated |
| `tracker` | `tracker=example-hd` | Tracker slug |
| `state` | `state=stalledUP,downloading` | qBittorrent state strings |
| `group` | `group=seeding` | Coarse buckets: `downloading`, `seeding`, `paused`, `checking`, `errored` |
| `category` / `tag` | `tag=archive` | Exact match |
| `risk` | `risk=at_risk,breached` | See [trackers.md](trackers.md) |
| `unregistered` | `unregistered=true` | Tracker message indicates removal |
| `cross_seed` | `cross_seed=true` | Only hashes present on >1 instance |
| `content_key` | `content_key=9f2c…` | Only one content group, for the Content view's link back |
| `ratio_lt` / `ratio_gt` | `ratio_lt=1.0` | |
| `added_before` / `added_after` | unix seconds | |
| `sort` | `sort=-up_speed` | `-` prefix for descending |
| `limit` / `cursor` | `limit=200` | Keyset pagination; `limit` max 1000 |

```json
{
  "items": [{
    "instance": 1, "instance_name": "seedbox-nl",
    "hash": "3f2a…", "name": "Some.Release.2024.1080p",
    "size": 8589934592, "progress": 1, "state": "stalledUP",
    "up_speed": 1048576, "dl_speed": 0,
    "uploaded": 21474836480, "downloaded": 8589934592, "ratio": 2.5,
    "added_on": 1758400000, "completion_on": 1758403600, "seeding_time": 864000,
    "category": "movies", "tags": ["archive"], "save_path": "/data/movies",
    "tracker": {"slug": "example-hd", "name": "Example HD", "message": null},
    "risk": "none", "cross_seed_count": 2, "stale": false
  }],
  "next_cursor": "eyJ…",
  "total": 10432,
  "revision": 88213
}
```

`revision` is a monotonic store counter. Pass it to the SSE stream to detect a missed
window; see below.

### Related reads

```http
GET /api/v1/torrents/{instance}/{hash}          full detail incl. trackers and note
GET /api/v1/torrents/{instance}/{hash}/history  ?range=7d  → samples for graphing
GET /api/v1/torrents/{instance}/{hash}/peers    live passthrough, not cached
GET /api/v1/torrents/{instance}/{hash}/files    live passthrough, not cached
PUT /api/v1/torrents/{instance}/{hash}/note     {"body": "..."}
```

Announce URLs are returned host-only, with the path replaced by `/<passkey>/announce`.
The full URL contains the tracker passkey and never leaves the process.

### `POST /api/v1/torrents` — add

`multipart/form-data`, so files and fields travel together:

| Field | Notes |
| --- | --- |
| `instance` | Required, target instance id |
| `file` | Repeatable `.torrent` upload |
| `magnet` | Repeatable magnet URI |
| `release_guid` | Repeatable Prowlarr release id — server fetches the `.torrent` itself |
| `category`, `tags`, `save_path` | Optional |
| `paused` | `true` adds it stopped (e.g. to hard-link before starting), `false` started; absent leaves it to the instance's own "do not start the download automatically" |
| `skip_checking`, `seq_download`, `first_last_piece` | Optional qBittorrent flags |
| `upload_limit`, `download_limit`, `ratio_limit`, `seeding_time_limit` | Optional |

`save_path` is validated against the instance's allowed prefixes. Response is
`{"added": [{"hash": "...", "name": "..."}], "duplicates": [...], "failed": [...]}`;
a hash already present on that instance is reported as a duplicate, not an error.

### `POST /api/v1/torrents/actions` — everything else

One endpoint, discriminated by `action`, so batching across instances has one code path:

```json
{
  "action": "set_category",
  "targets": [{"instance": 1, "hash": "3f2a…"}, {"instance": 4, "hash": "9b71…"}],
  "params": {"category": "archive"}
}
```

| `action` | `params` | Destructive |
| --- | --- | --- |
| `start` / `stop` | — | |
| `force_start` | `{"enabled": bool}` | |
| `recheck` | — | |
| `reannounce` | — | |
| `set_category` | `{"category": string}` | |
| `add_tags` / `remove_tags` | `{"tags": [string]}` | |
| `set_location` | `{"path": string, "confirm": true}` | yes — moves data |
| `set_limits` | `{"upload": int, "download": int, "ratio": float, "seeding_time": int}` | |
| `set_auto_tmm` | `{"enabled": bool}` | |
| `delete` | `{"delete_files": bool, "confirm": true}` | yes when `delete_files` |
| `cross_seed` | `{"to_instance": int, "save_path": string, "skip_checking": bool}` | |

`delete` and `set_location` require `"confirm": true`. `targets` is always an explicit
list — there is no "apply to current filter" server-side, because a filter that shifts
between rendering and submitting would delete the wrong torrents. The UI resolves its
selection to hashes first.

### `POST /api/v1/torrents/preflight`

Takes `{"targets": [...]}` and describes what an action is about to affect, so a
confirmation dialog can name the blast radius rather than ask an abstract question:

```json
{ "torrents": 3, "size_bytes": 41875931136,
  "instances": [{"instance": 1, "instance_name": "seedbox-nl", "count": 2}],
  "obligations": [{"tracker": "Example HD", "risk": "watch",
                   "detail": "ratio 0.40/1.00, seeded 1d2h/3d0h"}],
  "unregistered": 0 }
```

Response, including the partial case (HTTP 207):

```json
{ "ok": [{"instance": 1, "count": 1}],
  "failed": [{"instance": 4, "hash": "9b71…", "error": "instance_unreachable"}] }
```

## Instances, trackers, search

```http
GET    /api/v1/instances                 list with live state, totals, version
POST   /api/v1/instances                 create (tests connectivity first)
PUT    /api/v1/instances/{id}            update
DELETE /api/v1/instances/{id}            removes the instance and its mirrored rows
POST   /api/v1/instances/{id}/test       re-run the connectivity check
GET    /api/v1/instances/{id}/ssh        how tm reaches its storage: host, port, user, mappings, data_roots,
                                         link_dir, host_key (recorded by a test)
PUT    /api/v1/instances/{id}/ssh        {host, port, user, mappings, data_roots, link_dir}; an empty host forgets it
POST   /api/v1/instances/{id}/ssh/test   connect (recording the host key), check data roots and that the link
                                         folder takes hardlinks: {ok, host_key, checks: [{name, ok, detail}]}
GET    /api/v1/ssh/key                   tm's public key, for authorized_keys; made the first time it is asked for
GET    /api/v1/instances/{id}/preferences  save paths, categories, tags, speed limits

GET    /api/v1/trackers                  with torrent counts, totals, risk rollup
POST   /api/v1/trackers                  manual tracker (not in Prowlarr); slug from the name if left out, 409 if taken
GET    /api/v1/trackers/{slug}           one tracker, as in the list
PUT    /api/v1/trackers/{slug}           name, site; hosts listed are added
DELETE /api/v1/trackers/{slug}           torrents keep existing, unattributed
PUT    /api/v1/trackers/{slug}/retired   {retired}: gone for good, out of the library counts
POST   /api/v1/trackers/{slug}/hosts     {host}: bind an announce host, re-attributing its torrents
DELETE /api/v1/trackers/{slug}/hosts/{host}  unbind one of this tracker's hosts
GET    /api/v1/flaresolverr              {url}: where FlareSolverr answers, '' unset
PUT    /api/v1/flaresolverr              {url}; empty unsets it
POST   /api/v1/flaresolverr/test         {url?}: {url, version} when a FlareSolverr answers there (the stored one without url); 502 otherwise
GET    /api/v1/site-identity             the common User-Agent, Accept-Language and extra headers sent to tracker sites,
                                         tm's default, presets {firefox, chrome}, and headers: [[name, value], …] as the
                                         first request sends them
PUT    /api/v1/site-identity             {user_agent, accept_language, extra_headers}; empty is tm's own;
                                         extra_headers is one "Name: value" per line (422 for a header tm sets)
GET    /api/v1/trackers/{slug}/account   your account on its site: engine, base_url, auth, username, has_secret, last_* — never the secret
PUT    /api/v1/trackers/{slug}/account   {engine, base_url, auth, username, secret, enabled, via_flaresolverr, recipe}; an empty secret keeps the stored one; engine custom needs a recipe
DELETE /api/v1/trackers/{slug}/account   forget it (readings stay)
GET    /api/v1/trackers/{slug}/account/identity  what its site is shown: own (its own or the common one), and the
                                         identity as /site-identity gives it
PUT    /api/v1/trackers/{slug}/account/identity  {own, user_agent, accept_language, extra_headers}; own false goes back to
                                         the common one; a change drops the saved session; 404 without an account
POST   /api/v1/trackers/{slug}/account/refresh  log in and read now; a refusal is a 502 saying why
POST   /api/v1/trackers/{slug}/workbench/page     {base_url, auth, username, secret, via_flaresolverr, logged_in, url, session} → status, final_url, title, logged_in, forms, candidates, text (masked)
POST   /api/v1/trackers/{slug}/workbench/login    {…, login: {url, form, username_field, password_field}} → {logged_in, cookies} or {logged_in: false, error}; the session is kept 30 minutes
POST   /api/v1/trackers/{slug}/workbench/explain  {…, recipe} → what each step and figure of the recipe did, run afresh
GET    /api/v1/trackers/{slug}/stats     readings from the site, newest first (?limit=)
POST   /api/v1/trackers/{slug}/download/lookup  {torrent: id or URL} → {token, torrent_id, name, size, files, private, infohash, held}; the .torrent stays on the server
POST   /api/v1/trackers/{slug}/download  {token, instance, category, tags, save_path, paused}: add a looked-up torrent, as POST /torrents answers
GET    /api/v1/site-stats                every tracker's readings over the last ?days= (90), oldest first: [{slug, name, readings}]
GET    /api/v1/trackers/{slug}/subcategories  every library subcategory with this tracker's answer
PUT    /api/v1/trackers/{slug}/subcategories  {states: {subcategory id: allowed|ignored|unset}}
PUT    /api/v1/trackers/{slug}/policy    min_seed_time, min_ratio, hnr_window, …
GET    /api/v1/trackers/{slug}/categories
GET    /api/v1/trackers/unattributed     announce hosts bound to no tracker
GET    /api/v1/trackers/health           each site and announce host: up now, uptime 24 h / 7 d / 30 d, the week hour by hour
POST   /api/v1/trackers/health/run       probe now
GET    /api/v1/trackers/{slug}/usage      qBittorrent categories and tags in use
GET    /api/v1/trackers/{slug}/upload     that tracker's upload rules
PUT    /api/v1/trackers/{slug}/upload     set them
DELETE /api/v1/trackers/{slug}/upload/announce  forget the stored announce URL

GET    /api/v1/prowlarr                  config + last sync status
PUT    /api/v1/prowlarr                  base_url + api_key (tests first)
POST   /api/v1/prowlarr/sync             pull indexers, capabilities, categories
GET    /api/v1/search?q=&indexer=&cat=   proxied Prowlarr search — see prowlarr.md

GET    /api/v1/overview?range=24h        everything the homepage needs, in one call
GET    /api/v1/content/groups            content held by more than one torrent
GET    /api/v1/content/groups/{key}      one group: members, variants, related, trackers
GET    /api/v1/content/scan              scan progress
POST   /api/v1/content/scan/pause        stop the scan
POST   /api/v1/content/scan/resume       let it continue
POST   /api/v1/content/rescan            re-arm torrents for scanning
GET    /api/v1/content/groups/{key}/draft    remembered description fields
PUT    /api/v1/content/groups/{key}/draft    remember them
POST   /api/v1/content/groups/{key}/prepare  build an upload for one tracker
GET    /api/v1/content/groups/{key}/torrent  the rewritten .torrent itself

GET    /api/v1/stats?range=24h           dashboard rollups
GET    /api/v1/audit?limit=&cursor=      action history
GET    /api/v1/healthz                   unauthenticated liveness
GET    /metrics                          Prometheus, see observability.md
```

## `GET /api/v1/overview`

One request for the homepage: facts about the process, the totals, polling health, the
Prowlarr summary, retention, recent action counts, and the throughput series for the
selected range.

The instance and tracker lists are deliberately **not** repeated here — the UI already
holds them for its filter controls, and duplicating them would double the payload of the
most frequently loaded view.

```json
{ "app":  { "version": "1.2.0", "commit": "f7de3166", "go_version": "go1.26.5",
            "started_at": 1758400000, "uptime_seconds": 86400,
            "schema_version": 3, "schema_available": 3,
            "db_size_bytes": 282624, "revision": 1790066849919,
            "sessions": 1, "sse_clients": 2 },
  "totals": { "…": "as GET /stats" },
  "poll": { "interval_seconds": 3, "tracker_refresh_seconds": 60,
            "instances_configured": 3, "instances_enabled": 3, "instances_ok": 2,
            "stalest_success_age_seconds": 12 },
  "prowlarr": { "configured": true, "enabled": true, "indexers": 14,
                "last_sync_at": 1758390000 },
  "retention": { "samples_hours": 336, "rollups_hours": 17520,
                 "audit_hours": 8760, "maintenance_hour": 4 },
  "activity": { "since": 1758313600, "total": 9,
                "by_outcome": {"ok": 8, "partial": 1}, "by_action": {"start": 6} },
  "series": [{"t": 1758313600, "torrents": 412, "size": 0,
              "uploaded": 4398046511104, "downloaded": 0}],
  "range": "24h" }
```

`stalest_success_age_seconds` is how long ago the least recently polled *enabled*
instance last succeeded, or `-1` when one has never succeeded at all. It is the single
number that says "polling has quietly stopped" without reading the instance table.

`series` is **cumulative**, because that is what the instances report. Clients difference
consecutive points to get per-hour throughput and clamp negatives: a recheck, a removal
or a statistics reset makes the counter go down, and reading that as a wraparound would
invent an enormous spike.

## `GET /api/v1/trackers/{slug}/usage`

How a tracker's torrents are organised on the instances — the counterpart to
`/categories`, which is what the tracker *offers*:

```json
{ "items": [
    { "category": "movies", "torrents": 231, "size_bytes": 2199023255552,
      "tags": [{"tag": "archive", "torrents": 88}, {"tag": "4k", "torrents": 40}] },
    { "category": "", "torrents": 8, "size_bytes": 8589934592, "tags": [] } ] }
```

Categories are busiest-first, tags busiest-first within each, and torrents with no
category are reported under an empty `category` rather than dropped.

## `GET /api/v1/content/groups`

Content held by more than one torrent, largest first. `?missing=true` keeps only groups
absent from a tracker you use; `?tracker=`, `?q=`, `?min_hashes=` and `?limit=`/`?cursor=`
scope and page it.

```json
{ "items": [{
    "key": "9f2c…", "sample_name": "Some.Release.2024.2160p.REMUX-GRP",
    "content_size": 68719476736, "file_count": 3,
    "members": 3, "hashes": 2, "variants": 1, "verified": true,
    "unattributed": 0, "attribution_pending": false,
    "on":           [{"slug": "example-hd", "name": "Example HD"}],
    "missing_from": [{"slug": "astratorrent", "name": "AstraTorrent"}]
  }],
  "next_cursor": "eyJ…", "total": 812, "revision": 1790066849919 }
```

`members` counts `(instance, infohash)` pairs and `hashes` counts distinct infohashes;
they differ when the same torrent sits on two instances. `variants` is how many distinct
piece-hash sets the group holds — one means every member is *proven* byte-identical.

`verified: false` does **not** mean the members differ. Piece hashes only compare when
the piece length matches too, so a mismatch is an absence of proof, not evidence. Clients
must present this as `verified` / `unverified`, never as `different`.

While `unattributed` is non-zero the tracker sets are incomplete — those members have
not had their announce list fetched — and `missing_from` must not be presented as an
answer. `attribution_pending` is that condition as a boolean, so a client does not have
to know the rule.

> **Changed from the Go build.** `attribution_pending` is new to the response. In Go it
> existed only as a server-side method, so the two places `content.js` reads it were
> dead and an incomplete `missing_from` was shown as though it were the answer.

`GET /api/v1/content/groups/{key}` returns the same object plus `torrents` (every member
as a full torrent with `piece_digest`, `variant` and `verified`) and `related` (same
shape, different layout: the near misses).

## `GET /api/v1/content/scan`

```json
{ "enabled": true, "paused": false, "sweep": 3,
  "torrents": 19842, "hashes": 17201, "scanned": 14201, "pending": 3000,
  "retry": 32, "unsupported": 8, "groups": 812,
  "eta_seconds": 750, "cursor_prefix": "3f" }
```

`cursor_prefix` rather than the cursor: the full value is an infohash, and there is no
reason to hand one out. `POST …/scan/pause` and `…/scan/resume` return the same object.

## `POST /api/v1/content/groups/{key}/prepare`

Builds everything a tracker's upload form wants. The tool prepares and never submits —
see [upload.md](upload.md).

```json
{ "tracker": "gamma", "category": "2045", "title": "",
  "mediainfo": "…", "nfo": "", "screenshots": "", "notes": "",
  "save_draft": true }
```

```json
{ "tracker": {"slug": "gamma", "name": "Gamma"},
  "title": "Some.Release.2024.2160p.REMUX-GRP",
  "description": "[b]Some.Release…[/b]…",
  "category": "2045",
  "upload_url": "https://gamma.example/upload.php",
  "torrent": { "filename": "Some.Release….gamma.torrent", "size_bytes": 252,
               "infohash": "977329b8…", "previous_infohash": "0fb5f302…",
               "infohash_changed": true, "source_flag": "GAMMA", "has_announce": false },
  "source": {"instance": 1, "hash": "0fb5f302…"},
  "warnings": ["No mediainfo. Most private trackers require it…"] }
```

Warnings never block: the operator knows their tracker better than this does.
`infohash_changed` is `true` when a source flag was applied — the prepared torrent is
then deliberately a *different* torrent from the copy you hold.

`GET …/torrent?tracker=gamma` returns the bytes as `application/x-bittorrent` with a
`Content-Disposition`. It rebuilds rather than caching what prepare produced: the rewrite
is deterministic, so the bytes are identical and the infohash shown is the one that
downloads.

`GET/PUT …/draft` reads and writes the remembered description fields. They are keyed by
**content**, not by tracker, so the second upload of the same release starts filled in.

## `GET /api/v1/trackers/{slug}/upload`

That tracker's rules, plus the built-in defaults so an editor can show what a blank field
will produce. **A stored announce URL is never returned** — it carries a passkey — only
`announce_set`. `PUT` with an empty `announce_url` keeps the stored one; clearing it is
an explicit `DELETE`, so "leave blank to keep" cannot silently delete a passkey.

## The library

Everything under `/api/v1/library/`; [library.md](library.md) explains what it means.

| Endpoint | Does |
| --- | --- |
| `GET library/categories` | The tree, with work and release counts and qBittorrent names. |
| `POST library/categories` | Create: `{name, parent, kind, slug}` — `parent` 0 for top level. |
| `PUT library/categories/{id}` | Edit; omitted fields are left alone. |
| `DELETE library/categories/{id}?move_to=` | `move_to` is a subcategory id or `unsorted`; required when it holds works. |
| `PUT library/categories/{id}/qbit` | `{primary, aliases}`, replacing the subcategory's names. 409 names the owner of a taken one. |
| `GET library/qbit-categories` | qBittorrent names in use, with what each maps to. |
| `GET library/works?category=&q=&sort=&unseeded=&cursor=` | One row per title, with `trackers: {present, ignored, missing}`. `category` is a path; a top-level one covers its subcategories. |
| `GET library/works/{id}` | One title: every tracker's state and why, the season/volume tree, releases. |
| `GET library/works/{id}/texts` | Every text of its releases: `{release, kind, body}` with kind `lacale`, `sharewood`, `nfo`, or `screenshots` (pasted when preparing an upload). |
| `GET image-domains` | The decided image sites: `{domain, state, decided_at}`, state `allowed` or `blocked`. |
| `PUT image-domains` | `{host, state, exact}`: decide a site. `host` may be a URL; it records its registrable domain unless `exact`. |
| `DELETE image-domains/{domain}` | Undecide it: its images are held back and asked about again. |
| `PUT library/works/{id}` | `{title, year, subcategory}`. Answers `{id}`, which differs when a move merged it. |
| `POST library/works/merge` | `{into, works: […]}`. |
| `PUT library/works/{id}/ignores` | `{trackers: {slug: true \| false \| null}}`. |
| `GET library/unsorted` | Held releases not filed; `q`, `qbit` (`-` for none), `tracker` (`-` for unattributed), `instance`. |
| `POST library/releases/assign` | `{releases: […] or filter: {…}, subcategory, write_back}`; `subcategory` 0 unsorts. |
| `PUT library/releases/{id}` | `{work}`: move one release by hand. |
| `GET library/releases/{id}/texts/{kind}` | A description or NFO: `sharewood`, `lacale`, `nfo`. |
| `GET library/qbit/mismatches`, `POST library/qbit/apply` | Held torrents whose qBittorrent category disagrees with their subcategory; set them. |
| `POST library/sync` | Run the held-torrent sync now. |
| `GET library/disk`, `POST library/disk/run` | The last disk scan and what it found unseeded; scan now. |
| `GET / PUT / DELETE library/tmdb` | The key (write-only), language, and how far the lookups are. |
| `POST library/tmdb/run` | Start a lookup pass now. |
| `GET library/works/{id}/tmdb`, `POST …/tmdb/search`, `POST …/tmdb`, `DELETE …/tmdb` | Candidates, a manual search, a pick, and "look it up again". |
| `GET library/works/{id}/poster` | The poster, cached by tm; 404 when there is none. |

Errors add three codes: `validation` (422) for content filed on a top-level category and
the like; `tmdb_not_configured` (503); `tmdb_error` (502).

## Cross-seed

See [cross-seed.md](cross-seed.md). A match's `.torrent` is never served.

```
GET    /api/v1/cross-seed                the run going, the last runs, the trackers a run can search,
                                         match counts by state, ssh_instances, running (the worker is up)
GET    /api/v1/cross-seed/settings       auto_proven, partial, partial_threshold, small_file_bytes,
PUT    /api/v1/cross-seed/settings       size_tolerance, delay_s, research_days, min_size_bytes, label, tag, category
POST   /api/v1/cross-seed/runs           {trackers: [slug], instances?, categories?, torrents?, data?, again?} → 201;
                                         422 for a tracker Prowlarr cannot search, or a run already going
GET    /api/v1/cross-seed/runs/{id}      the run, and what became of each content it looked at
POST   /api/v1/cross-seed/runs/{id}/pause | /resume | /cancel
GET    /api/v1/cross-seed/matches?state=&run=&limit=   matches, newest first; state repeats
POST   /api/v1/cross-seed/matches/approve  {ids} — pending, failed or rejected → approved: added, rechecked
POST   /api/v1/cross-seed/matches/reject   {ids}; both answer {changed, unchanged}
```

The stream sends `cross_seed` when a run moves on or a match changes.

## `GET /api/v1/events` — SSE stream

```
GET /api/v1/events?revision=88213
Accept: text/event-stream
```

The hub sends named events; `id:` carries the store revision, so the browser's automatic
`Last-Event-ID` reconnect resumes where it left off.

```
event: torrents
id: 88214
data: {"changed":[{"instance":1,"hash":"3f2a…","up_speed":2097152,"ratio":2.51}],
       "removed":[{"instance":4,"hash":"9b71…"}]}

event: instance
id: 88215
data: {"instance":3,"state":"unreachable","error":"connection refused"}

event: resync
id: 88216
data: {"reason":"revision_gap"}
```

| Event | Meaning |
| --- | --- |
| `torrents` | Partial rows: only the fields that changed, plus the key. |
| `instance` | Instance state/totals changed. |
| `tracker` | Policy or sync changed; affects risk badges. |
| `action` | An action completed (so other tabs update). |
| `content` | Content-scan progress changed; refresh the banner. |
| `resync` | The client is too far behind — refetch `GET /torrents` and continue. |
| `shutdown` | The server is stopping: close the stream, and reconnect after `retry_ms` (10 s). |
| `ping` | Comment-only keepalive every 20s, to defeat idle proxy timeouts. |

The hub keeps a bounded ring buffer of recent deltas: `server.sse_backlog` of them, and at
most 5,000 changed torrents in all, since a delta grows with the poll interval. It keeps
none once no page has been open for a minute. A reconnect whose `Last-Event-ID` predates
the buffer gets a `resync` rather than a silently incomplete stream. Deltas are
coalesced per connection at a configurable minimum interval (default 500ms) so a burst on
a busy instance cannot flood a slow client, and a client whose send buffer fills is
dropped with a `resync` on its next connect.

**Stopping.** uvicorn's shutdown waits for open connections before the application's own
shutdown runs, and an event stream never ends by itself, so an open tab used to hold a
stopping server for the whole `server.shutdown_grace`. Now, as shutdown begins, every
stream is sent `event: shutdown` with `{"retry_ms": 10000}` and ends, and the process
exits at once — in under a second with a tab open, against the grace period before. A
stream opened in the moment before the socket closes gets the same event straight away.
The first frame of every stream also carries `retry: 10000`, so if the process dies
without announcing it, the browser's own reconnects wait ten seconds rather than its
default few.

Only torrents matching the connection's **subscribed filter** are sent; the browser
declares it on connect with the same query parameters as `GET /torrents`. Watching one
tracker's 200 torrents should not stream all 100k.
