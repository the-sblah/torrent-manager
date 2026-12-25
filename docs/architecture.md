# Architecture

## Shape

One process. One SQLite file. No broker, no external cache, no sidecar.

```
                     ┌──────────────────────── tm (one process, one loop) ─────────────────────┐
                     │                                                                         │
  browser ──HTTP/1.1─┼─▶ uvicorn ─────┬─▶ api routers ──▶ store (SQLite) ◀─┬── poller pool     │
      ▲              │                │                       ▲             │   (1 task        │
      │              │                ├─▶ sse hub ────────────┘             │    per instance) │
      └──SSE─────────┼────────────────┘                                     │        │         │
                     │                └─▶ static assets (package data)      │        │         │
                     │                                                      │        ▼         │
                     │   action dispatcher ──────────────────────────────────┴──▶ qbit client   │
                     │            │                                                            │
                     │            └────────────────────────────────▶ prowlarr client           │
                     └─────────────────────────────────────────────────────────────────────────┘
                                          │                                  │
                                          ▼                                  ▼
                              qBittorrent instances (N)              Prowlarr (1)
```

Data flows in exactly two directions:

- **Inbound (hot path).** Pollers → store → SSE hub → browser. Continuous, per instance,
  never blocked by the HTTP layer.
- **Outbound (cold path).** Browser → api handler → action dispatcher → qbit client →
  instance. Synchronous from the user's point of view; the resulting state change is
  observed by polling, not assumed. After an action the instance is polled at once, then
  at least every 2 s for 10 s, whatever its interval.

The important consequence: **handlers never write torrent state into the store.** A
successful pause returns "accepted", and the row flips to paused when the instance says
so. This removes an entire class of divergence bug at the cost of a moment's latency,
which the UI hides with an optimistic pending marker.

## Package layout

```
tm/cli/                 the command surface; one module per command group
tm/config.py            YAML bootstrap file, env overrides, validation
tm/store/               SQLite access, migrations, queries; the only SQL in the project
tm/models.py            Pydantic models shared across layers (no behaviour, no imports)
tm/qbit/                qBittorrent Web API v2 client, pool, incremental view
tm/prowlarr.py          Prowlarr v1 API client (indexers, capabilities, search, grab)
tm/indexer.py           Prowlarr joined to the mirror: sync, search, annotation
tm/poller/              per-instance poll loop, risk evaluation, maintenance
tm/policy.py            tracker policy evaluation → risk states
tm/action.py            write dispatcher: validation, fan-out, audit
tm/api/                 HTTP routers, middleware, error envelope, static handler
tm/sse.py               broadcast hub, client registry, delta framing
tm/auth.py              argon2id hashing, session cookies, CSRF
tm/secret.py            encryption of stored credentials
tm/content/             content-identity keys and the background scan
tm/library/             release-name parsing, the library sync, TMDB lookups, the Sharewood import
tm/tmdb.py              TMDB client (search, details, posters)
tm/upload/              prepared uploads: templates and assembly
tm/torrentfile/         bencode decode/encode, .torrent rewriting
tm/metrics.py           Prometheus collectors
tm/web/                 the frontend itself (html, css, js) — see frontend.md
tm/migrations/          numbered .sql files, shipped as package data
docs/                   this documentation
```

`Store` is composed from one mixin per subject area; `tm.store.Store` is the class that
inherits them all. Nothing outside `tm/store/` contains SQL.

Rules that keep this from rotting:

- `tm/models.py` imports nothing from the project. Everything may import it.
- Only `tm/store/` contains SQL. Routers never see a connection.
- `tm/qbit/`, `tm/prowlarr.py` and `tm/tmdb.py` know nothing about the store or the config
  file; they take connection details and return typed results.
- `tm/api/` performs no I/O against instances directly — it goes through `tm/action.py`,
  so validation and audit cannot be bypassed. The library's qBittorrent write-back goes
  the same way.

## The poll loop

One asyncio task per instance, all supervised by the poller pool. Each iteration:

1. Ensure a session. qBittorrent's `/api/v2/auth/login` returns an `SID` cookie; the
   client reuses it and re-authenticates on a `403`.
2. Call `/api/v2/sync/maindata?rid=<last>`. This is qBittorrent's **incremental** endpoint:
   it returns only what changed since the given request id, plus a new `rid`. A full
   snapshot arrives when `full_update: true` (first poll, or after the server rotated
   its buffer). Using this instead of `/torrents/info` is what makes a 10k-torrent
   instance cheap to watch at a 3-second cadence.
3. Normalise the delta into `model.TorrentDelta` — added, changed-fields, removed.
4. Apply to the store: upsert changed torrents, soft-delete removed ones, refresh
   instance totals. Most rows moved only by a counter and are not written yet; see
   [What waits before it is written](#what-waits-before-it-is-written).
5. Read the changed rows back, enriched, and emit the delta to the SSE hub. The hub only
   forwards; it never queries. The store has the delta first, so a page that fetches and a
   page that listens agree. With no page open for a minute this step is skipped, and one
   that comes back later gets a `resync`.
6. Periodically (default every 60s, independent of the fast loop) fetch per-torrent
   tracker lists for torrents whose tracker attribution is unknown, and write history
   samples.

Failure handling is per instance:

- Transport or auth failure → exponential backoff, 1s → 60s, with jitter. `rid` is reset
  to 0 so the next success is a full resync. An action on the instance or new settings end
  the wait.
- The instance's row is marked `unreachable` with the error and a timestamp. The UI
  renders its torrents dimmed and stale-labelled rather than hiding them, because
  "I can't see it" and "it's gone" must look different.
- `N` consecutive failures raise a metric, not a shutdown.

### Version compatibility

qBittorrent 5.0 renamed `/torrents/pause` and `/torrents/resume` to `/torrents/stop` and
`/torrents/start`. The client probes `/api/v2/app/webapiVersion` on login, caches the
version per instance, and selects endpoint names from it. Because the endpoint name is
chosen before the request is built, the probe is forced to happen first rather than
lazily — otherwise the first call after startup always picks the older name.

Two more real-world shapes the client has to accept:

- **Any 2xx is success.** Most calls answer `200` with a short body, but a `204 No
  Content` is normal — notably from `/auth/login` when qBittorrent is set to bypass
  authentication for the caller's subnet, which is a common localhost and seedbox setup.
  A login is treated as failed only when the body is an explicit `Fails.`.
- **`Ok.` is not guaranteed.** With bypassed authentication there is no `SID` cookie and
  no body at all. The session is still live, and a later `403` re-authenticates as usual.

### What waits before it is written

SQLite writes whole pages, to the log and then to the database. Each delta has a good part
of the seeding torrents, only because their seeding time moved, so writing it in full
rewrote most pages of the table at every poll. `tm/store/deferred.py` holds the *live
columns* of `torrents` in memory and writes them at two paces:

| Held in memory | Written |
| --- | --- |
| What a transfer moves: speeds, uploaded, downloaded, ratio, progress, the exact state | every 5 min |
| The clocks: ETA and seeding time, and when a torrent's announces were last read | every hour |

A normal stop writes everything. A killed process loses nothing for good: the next poll
reads it again from the instance.

**What decides something does not wait.** It is in the database before it is published: a
torrent that comes, goes, completes or enters another state group, its name, category,
tags and paths, its risk. Its first byte, and an upload or a seeding time that falls, are
written at once too: another process must not go on reading that nothing is owed. The ratio
it reads may still be five minutes old.

Only the disk is behind, not the readers. The store lays the live columns it holds over the
rows it reads, and SQL that sums, sorts or filters on one calls `live()`, a function each
connection has; build it with `live_sql()`. **A query that reads one of those columns any
other way gets a value up to an hour old.** Another process, such as the CLI, sees what was
last written.

`live()` runs in Python for each row, and needs the interpreter for it. A thread that
computes gives that up every 5 ms by default, which would make a sort wait 5 ms per torrent
while release names are parsed; `tm serve` lowers it to 0.1 ms for the whole process.

What is held for an instance or a torrent that another process removes goes with it, even
if a new instance was given the same id since. Memory is one small entry per torrent.

### History points

A torrent's history point is stored only if it differs from its last one. Most torrents
transfer nothing most of the time, and each point is on a disk page of its own. One more
row per bucket, under an empty infohash, says that the instance was sampled then.
`Store.samples` reads both and gives a point for every bucket since the torrent was last
added, so nobody else has to know.

## The write path

`internal/action` is the only way state changes reach an instance.

1. **Resolve.** A request names torrents as `(instance_id, infohash)` pairs. Each is
   looked up in the store; unknown pairs fail the whole request before anything is sent.
2. **Authorise & validate.** Destructive actions (`delete`, `move`, `set_location`) check
   an explicit confirmation field. Save-path moves are checked against the instance's
   allowed path prefixes from config.
3. **Group.** Pairs are grouped by instance so each instance receives one batched call
   (qBittorrent accepts pipe-separated hash lists) instead of one call per torrent.
4. **Dispatch.** Groups run concurrently, one task per instance, bounded by a
   timeout.
5. **Audit.** Every group writes an `audit_log` row: action, hashes, instance, outcome,
   instance response, duration.
6. **Report.** The response is per-instance partial success — `{"ok": [...], "failed":
   [{"instance": 2, "error": "..."}]}`. A partial failure is a 207, not a 500, because
   the user needs to know *which* half happened.

Adding a torrent is the one action that is not a fan-out: it targets exactly one
instance, may carry a file upload or a magnet, and (when the source is a Prowlarr
release) fetches the `.torrent` server-side before forwarding it. See
[prowlarr.md](prowlarr.md).

## Concurrency and ownership

| State | Owner | Access by others |
| --- | --- | --- |
| A row in `torrents` | the instance's poller | read-only via store queries |
| Live columns not yet written | `store` | through its reads; written by the poller's supervisor |
| `rid` / session cookie | the instance's qbit client | not shared |
| SSE client set | the hub | via channel send only |
| SQLite connection | `store` | pooled; writes serialised by WAL + a single writer conn |

SQLite runs in WAL mode with `busy_timeout`, one dedicated writer connection and a
read pool. Pollers batch their writes per iteration, so writer contention is bounded by
the number of instances times the poll rate, not by torrent count.

## Why these choices

- **SQLite over in-memory** — history for graphs, survival across restarts, and the
  ability to answer "show everything sorted by ratio" without fanning out. One file is
  still a trivial deployment.
- **SSE over WebSockets** — the data flow is one-directional (server → browser). SSE is
  plain HTTP, auto-reconnects in the browser with `Last-Event-ID`, needs no framing
  library, and survives reverse proxies that dislike upgrades. Commands travel over
  ordinary `POST`s, where their status codes are useful.
- **SSE over client polling** — the poller already knows the exact moment something
  changed; re-deriving that in the browser wastes a request per tab per interval.
- **Prowlarr over per-site adapters** — tracker definitions, categories and search are a
  maintenance treadmill. Prowlarr already runs that treadmill and most users of this
  tool already run Prowlarr.
