# Configuration

Configuration is split deliberately into two tiers, because the answers to
"what do I need before the process can start?" and "what do I want to change while it's
running?" are different.

| Tier | Lives in | Editable at runtime | Contents |
| --- | --- | --- | --- |
| **Bootstrap** | `config.yaml` + env vars | No — restart required | listen address, DB path, secret key, log level, TLS, retention |
| **Operational** | SQLite, via the UI | Yes — takes effect immediately | qBittorrent instances, Prowlarr server, trackers, policies |

The reason for the split: instances and policies are things you fiddle with, from a
browser, while looking at data. Making them file-only means editing YAML and restarting
to add a seedbox. Conversely, the listen address and the encryption key cannot live in
the database — one is needed to serve the UI, the other to decrypt the database's own
secrets.

## Bootstrap file

Resolution order, first match wins:

1. `--config <path>`
2. `$TM_CONFIG`
3. `./config.yaml`
4. `$XDG_CONFIG_HOME/torrent-manager/config.yaml`
5. `/etc/torrent-manager/config.yaml`

Every field has a working default; a missing file is not an error. `tm config init`
writes a fully commented starter file, and `tm config check` validates one and prints
the effective resolved values with secrets redacted.

```yaml
# config.yaml — all values shown are the defaults

server:
  listen: "127.0.0.1:8080"        # bind loopback by default; see § Exposure
  base_path: "/"                  # set when reverse-proxied under a subpath
  trusted_proxies: []             # CIDRs whose X-Forwarded-For is believed
  read_timeout: 15s
  write_timeout: 30s              # generous: covers .torrent uploads
  shutdown_grace: 10s
  sse_backlog: 20                 # live-update deltas kept for reconnects, 5,000 rows at most
  tls:
    cert_file: ""                 # both empty = plain HTTP (terminate TLS upstream)
    key_file: ""

database:
  path: "./tm.db"
  busy_timeout: 5s
  # Retention windows; see data-model.md § Retention
  retain_samples: 336h            # 14 days
  retain_rollups: 17520h          # 2 years
  retain_audit: 8760h             # 1 year
  maintenance_hour: 4             # local-time hour for the nightly prune

security:
  # Key used to encrypt stored instance passwords and the Prowlarr API key.
  # Provide exactly one of these. If none is set, tm generates a key on first run
  # and writes it to <database.path>.key with mode 0600.
  secret_key: ""                  # 32 bytes, base64 — prefer the env var
  secret_key_file: ""
  session_ttl: 720h               # 30 days
  session_idle_ttl: 168h          # 7 days without use ends a session
  cookie_secure: true             # set false only for plain-HTTP local testing
  cookie_same_site: "lax"
  login_rate_limit: 5             # failed attempts per 15 min per IP, then 429

content:
  enabled: true                   # the content-identity scan
  batch: 20                       # exports per tick
  interval: 5s                    # gap between ticks while work remains
  idle_interval: 15m              # gap after a sweep that found nothing
  retry_backoff: 1h
  max_attempts: 6

disk:                             # the media library on disk; see library.md
  roots: []                       # path=subcategory, e.g. /media/Films=video/movies
  path_map: []                    # qbit-prefix=local-prefix, e.g. /data=/media
  interval: 24h
  extensions: [.mkv, .mp4, …]     # media files; everything else is ignored

health:                           # probing tracker sites and announce hosts; see trackers.md
  interval: 5m                    # 0 turns it off
  timeout: 15s
  retain: 90d

poll:
  interval: 3s                    # default; overridable per instance, see § Poll interval
  tracker_refresh: 60s            # how often unattributed torrents get tracker lookups
  timeout: 20s                    # per HTTP request to an instance
  backoff_min: 1s
  backoff_max: 60s
  max_concurrent_instances: 16

actions:
  # Deleting torrent *data* is irreversible. When true, the API requires
  # "confirm": true and refuses wildcard/filter-based targeting.
  require_delete_confirmation: true
  max_batch: 500                  # torrents per action request
  timeout: 60s

log:
  level: "info"                   # trace|debug|info|warn|error
  format: "auto"                  # auto|json|console — auto picks console on a TTY
  include_caller: false

metrics:
  enabled: true
  path: "/metrics"
  listen: ""                      # empty = same server; set "127.0.0.1:9090" to split
  require_auth: false             # when on the main listener, gate behind the session
```

### Environment overrides

Every scalar maps to `TM_` + the path, upper-cased, `_`-separated:

```console
TM_SERVER_LISTEN=0.0.0.0:8080
TM_DATABASE_PATH=/var/lib/tm/tm.db
TM_SECURITY_SECRET_KEY=$(openssl rand -base64 32)
TM_LOG_LEVEL=debug
TM_LOG_FORMAT=json
```

Env vars beat the file, flags beat env vars. Only the bootstrap tier is overridable this
way — there is no `TM_INSTANCE_1_URL`, on purpose. Instances are operational state.

## Operational settings

Managed from the UI (Settings), persisted in SQLite, validated the same way regardless of
entry point. See [data-model.md](data-model.md) for the exact columns.

**qBittorrent instance**

| Field | Notes |
| --- | --- |
| Name | Unique; used in the UI, in logs and as a metric label. |
| Base URL | Scheme + host + port + any subpath, e.g. `https://box.example/qb`. |
| Username / password | Password encrypted at rest. |
| Enabled | Disabled instances keep their rows but are not polled. |
| Poll interval | Seconds; empty follows `poll.interval`. Applies at once. See [Poll interval](#poll-interval). |
| Allowed save paths | Prefixes that `set_location`/move may target. Empty = any path. |
| Skip TLS verify | For self-signed certs. Logged as a warning on every startup. |

Adding or editing an instance runs a **connectivity test before saving**: login, probe
`app/webapiVersion`, count torrents. The form reports the actual error rather than
saving a broken entry that only fails later in a log line nobody reads.

**Prowlarr** — base URL and API key, with the same test-before-save behaviour
(`/api/v1/health` plus an indexer list). One Prowlarr server is supported; see
[prowlarr.md](prowlarr.md).

**Trackers and policies** — mostly populated by Prowlarr sync, then hand-tuned. A
tracker can also be created manually, for a private tracker Prowlarr does not index.
Announce hosts are learned automatically from observed torrents and offered as
suggestions. See [trackers.md](trackers.md).

### Poll interval

`poll.interval` (`TM_POLL_INTERVAL`) is the default, read at startup. Each instance can
have its own, in its settings or with `tm instance edit <name> --poll-interval 30`; that
applies without a restart, at once from the settings and within 15 s from the CLI.

It sets how old what you see may be: speeds, progress, and changes made outside tm. The
result of an action shows within seconds anyway, because it has the instance polled at
once. A longer interval spares the instance and some CPU, not the disk: what a poll finds
is written at the same pace whatever the interval. Keep it at five minutes or less, or the
history charts miss points.

## Secrets

Instance passwords and the Prowlarr API key must be *recoverable* plaintext — qBittorrent
takes a password on login, and Prowlarr takes its key on every request — so hashing is
not an option. They are encrypted instead.

- **Cipher:** XChaCha20-Poly1305 (AEAD), per-value random nonce, stored as
  `nonce || ciphertext` in a `BLOB`.
- **Key:** 32 bytes from `security.secret_key`, `security.secret_key_file`, or
  `TM_SECURITY_SECRET_KEY`. Absent all three, one is generated on first run and written
  next to the database as `tm.db.key`, mode `0600`, with a warning naming the file.
- **Associated data:** the row identity (`"instance:<id>"`), so a ciphertext cannot be
  moved between rows.
- **Losing the key** means re-entering credentials, nothing worse. The UI shows an
  "undecryptable" state per instance instead of failing to start.
- **Rotation:** `tm secret rotate --new-key-file <path>` re-encrypts every stored secret
  in one transaction.

The login password for the app itself is different — it is only ever *verified*, so it is
hashed with **argon2id** (64 MiB, 3 iterations, parallelism 4) and never decryptable.

A tracker's **announce URL** for preparing uploads is encrypted the same way and with
the same associated data scheme (`"upload:<tracker id>"`). It is never returned by the
API — only whether one is stored — because it carries a passkey.

### What is redacted

`tm config check`, the audit log's `params`, all log output and every API response redact
passwords, API keys, session tokens and announce URLs. Announce URLs are included in that
list because they **contain the tracker passkey** — leaking one in a screenshot is enough
to get an account banned. The UI displays announce URLs with the passkey masked, and
`torrent_trackers.url` is never returned by the API in full; only the host is.

## Exposure

The default listen address is `127.0.0.1`. This service can delete terabytes of data with
one authenticated request, so:

- Put it behind a TLS-terminating reverse proxy, or set `server.tls`.
- Keep `cookie_secure: true` anywhere other than local testing.
- Set `trusted_proxies` if you rely on `X-Forwarded-For` — the login rate limiter uses the
  client IP, and an untrusted header makes it trivially bypassable.
- Built-in auth is a single account. It is a lock on the door, not defence in depth; an
  additional layer (Tailscale, an authenticating proxy) is recommended and the docs will
  not pretend otherwise.
