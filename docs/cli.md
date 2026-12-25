# CLI

`tm` is one console script built on [Typer](https://typer.tiangolo.com/). `tm serve` runs
the service; everything else exists so that operating it — and scripting it — does not
require the browser.

Subcommands that touch torrents talk to the **local database and the instances directly**,
not to a running server over HTTP. That means they work whether or not `serve` is running,
and it means two writers can hit the same SQLite file; WAL mode and the busy timeout make
that safe, and pollers tolerate a torrent changing underneath them by design.

While `serve` runs, the speeds, bytes, ratio and progress a command reads may be five
minutes old, the ETA and seeding time an hour. See
[architecture.md](architecture.md#what-waits-before-it-is-written).

## Global flags

| Flag | Env | Default | Notes |
| --- | --- | --- | --- |
| `--config`, `-c` | `TM_CONFIG` | see [configuration.md](configuration.md) | Bootstrap file path |
| `--db` | `TM_DATABASE_PATH` | `./tm.db` | Overrides the config file |
| `--log-level` | `TM_LOG_LEVEL` | `info` | `trace`…`error` |
| `--log-format` | `TM_LOG_FORMAT` | `auto` | `auto`, `json`, `console` |
| `--output`, `-o` | | `table` | `table`, `json`, `csv` — see *Output* below |
| `--no-color` | `NO_COLOR` | | Also honoured when stdout is not a TTY |
| `--yes`, `-y` | | | Skip interactive confirmation for destructive commands |
| `--timeout` | | `60s` | Per-command deadline |

## Commands

### `tm serve`

```console
$ tm serve [--listen 0.0.0.0:8080] [--no-poll] [--no-metrics]
```

Starts the HTTP server, the pollers and the maintenance loop. Applies pending migrations
first, refusing to start on a downgrade. `SIGINT`/`SIGTERM` drain: stop accepting, close
SSE connections with a final `resync`, let in-flight actions finish within
`server.shutdown_grace`, checkpoint WAL, exit.

`--no-poll` serves the cached data without contacting instances — useful for
inspecting a database from a backup.

### `tm config`

```console
$ tm config init > config.yaml   # commented starter file
$ tm config check                # validate; print effective values, secrets redacted
$ tm config path                 # which file would be loaded, and why
```

`config check` exits non-zero on invalid config, which makes it a usable pre-deploy gate.

### `tm migrate`

```console
$ tm migrate              # apply pending migrations
$ tm migrate --status     # current version, available version, pending files
$ tm migrate --dry-run    # print the SQL that would run, to stdout
```

### `tm user`

```console
$ tm user set-password [--username admin]   # prompts twice, never takes it as a flag
$ tm user show                              # username, last change, session count
$ tm user sessions revoke --all
```

The password is read from the terminal with echo disabled, or from stdin when piped. It
is never accepted as an argument — argv is visible in `ps` and lands in shell history.

### `tm instance`

```console
$ tm instance list
$ tm instance add    --name seedbox-nl --url https://box.example:8080 --username admin
$ tm instance edit   seedbox-nl --poll-interval 10 --disable
$ tm instance test   seedbox-nl
$ tm instance remove seedbox-nl [--purge]
$ tm instance ssh key                               # tm's public key, for authorized_keys
$ tm instance ssh set seedbox-nl --host seedbox.example --user tm \
    --map "/downloads => /mnt/pool/downloads" --data-root /downloads/library \
    --link-dir /downloads/cross-seed
$ tm instance ssh test seedbox-nl                   # records the host key; checks the folders
$ tm instance ssh show seedbox-nl
```

`add` and `edit` prompt for the password interactively. `test` performs the same check as
the UI — login, version probe, torrent count — and exits non-zero on failure, so it works
in a health script. `remove` keeps history unless `--purge` is given.

### `tm torrent`

The read and write surface, with the same filters as the API:

```console
$ tm torrent list --tracker example-hd --risk at_risk --sort -ratio --limit 50
$ tm torrent list --instance seedbox-nl --state stalledUP -o json | jq -r '.[].hash'
$ tm torrent show <hash> [--instance seedbox-nl]
$ tm torrent add  --instance seedbox-nl --category movies ./file.torrent
$ tm torrent add  --instance seedbox-nl "magnet:?xt=urn:btih:…"
```

Actions take targets as `instance/hash` pairs, or read them from stdin — which is the
point of the `-o json` above:

```console
$ tm torrent stop      seedbox-nl/3f2a… seedbox-de/9b71…
$ tm torrent start     --from-stdin
$ tm torrent recheck   --from-stdin
$ tm torrent reannounce --tracker example-hd --state stalledUP
$ tm torrent tag add archive --from-stdin
$ tm torrent category set archive seedbox-nl/3f2a…
$ tm torrent delete --delete-files seedbox-nl/3f2a…
```

Destructive commands (`delete`, `move`) require confirmation: they print what will happen
— count, instances, total size, whether data is erased, and any open tracker obligations —
and wait for `yes`. `--yes` skips the prompt, and is the flag to reach for in scripts
after checking the same selection with `list` first.

Filter flags may be used instead of explicit targets for non-destructive actions only.
For `delete` and `move`, targets must be explicit or piped, because a filter that matches
one set when you read it and another when it runs is exactly how the wrong terabyte gets
erased.

### `tm tracker`

```console
$ tm tracker list                              # counts, size, upload, risk rollup
$ tm tracker show example-hd
$ tm tracker retire example-hd [--undo]       # gone for good: no live copy, out of the library counts
$ tm tracker policy set example-hd --min-seed-time 72h --min-ratio 1.0 --hnr-window 14d
$ tm tracker hosts add example-hd announce.example.org
$ tm tracker unattributed                      # hosts with no tracker, by torrent count
$ tm tracker account set example-hd --engine unit3d --auth password -u me   # asks for the secret
$ tm tracker account show | refresh | remove example-hd
$ tm tracker stats example-hd [-n 30]          # readings from the tracker's own site
$ tm tracker browser show | set --user-agent "…" | --preset firefox|chrome --accept-language "…" [-H "DNT: 1" …]
$ tm tracker account identity example-hd                  # its identity: the common one, or its own
$ tm tracker account identity example-hd --preset chrome  # its own; --own alone is tm's own name
$ tm tracker account identity example-hd --common         # back to the common one
$ tm tracker flaresolverr show | set http://flaresolverr:8191     # checked before it is kept
$ tm tracker account set example-hd --engine xbtit --auth password -u me --flaresolverr
$ tm tracker account set mam --engine mam --auth cookie   # asks for the mam_id
$ tm tracker download example-hd <id | …/torrents/<id>> -i <instance> [-c category] [--paused]
```

### `tm content`

```console
$ tm content status                         # scan progress and what is left
$ tm content scan [--once] [--batch 20]     # run the scan in the foreground
$ tm content pause                          # stops a scan inside `tm serve` too
$ tm content resume
$ tm content groups [--missing] [--tracker example-hd] [-q query]
$ tm content show <key | instance/hash>
$ tm content rescan <instance/hash ...> | --all
```

`show` takes either a group key or a torrent, because in practice you have a torrent in
front of you rather than a digest.

`groups --missing` exits **2** when anything is missing from a tracker you use, so it
works as a cron check. `scan` refuses to start when a server looks to be scanning
already — two scanners are safe, since the writes are idempotent, but they duplicate
work — and `--force` overrides that.

See [content.md](content.md) for what the scan costs and why it is pausable.

### `tm cross-seed`

Finds held content on other trackers. See [cross-seed.md](cross-seed.md).

```console
$ tm cross-seed run -t blutopia -t aither [-i seedbox-nl] [-c tv] [--data] [--again] [--foreground]
$ tm cross-seed status | pause | resume | cancel
$ tm cross-seed matches [--state pending]
$ tm cross-seed approve 12 13 | reject 15
$ tm cross-seed settings [--auto-proven/--no-auto-proven] [--label none|tag|category|both] \
    [--tag cross-seed] [--category xseed] [--delay 30] [--research-days 7] [--min-size-mib 50]
```

### `tm library`

```console
$ tm library category list | add | edit | remove | map | unmap
$ tm library qbit                                   # qBittorrent names in use
$ tm library sync
$ tm library disk scan | status | unseeded         # the media library on disk
$ tm library unsorted [-q …] [--qbit -] [--tracker …] [--instance N]
$ tm library assign video/movies [ids…] [--qbit video-films] [--no-write-back]
$ tm library unsort <ids…>
$ tm library apply-mapping [video/movies]
$ tm library work rename | move | merge
$ tm library import-sharewood ./sync-sharewood [--dry-run] [--workers N]
$ tm library images list | allow | block | forget
```

A category is named by its path (`video/movies`) or id. `assign` exits **2** when setting
a qBittorrent category failed on some instance. See [library.md](library.md), which has
every command with an example.

### `tm backup` / `tm restore`

```console
$ tm backup [-f tm-backup.tar.gz] [--no-posters] [--include-key]
$ tm restore tm-backup.tar.gz [--force]
```

A `.tar.gz` of a consistent database snapshot and the TMDB poster cache, safe to take
while `tm serve` runs. The encryption key is left out unless `--include-key` is given;
both commands say where the key is when it is not in the archive. `restore` refuses to
replace an existing database or key without `--force`, and checks the archive before
writing anything. See [data-model.md § Backups](data-model.md#backups).

### `tm upload`

```console
$ tm upload template show <tracker>
$ tm upload template set <tracker> --source-flag GAMMA --announce
$ tm upload prepare <key | instance/hash> --tracker gamma --out ./uploads
```

Prepares; never submits. The output is a title, a category, a BBCode description and a
`.torrent` rewritten for the target — you paste them into that tracker's own form.

`--announce` prompts rather than taking a flag: an announce URL carries a passkey, and
argv is visible in `ps` and lands in shell history. `prepare` exits **2** when it has
warnings, so a scripted run notices them.

See [upload.md](upload.md).

### `tm prowlarr`

```console
$ tm prowlarr set --url http://prowlarr:9696   # prompts for the API key
$ tm prowlarr sync [--force]
$ tm prowlarr indexers
$ tm prowlarr search "query" --indexer example-hd --cat 2000 --limit 20
```

Grabbing is a UI action, not a CLI one. A release's download URL is only known from the
search that returned it, and that cache lives in the serving process — a separate `tm`
invocation has nothing to resolve a guid against. The CLI equivalent is to download the
`.torrent` yourself and `tm torrent add` it.

### `tm secret rotate`

```console
$ tm secret rotate --new-key-file ./new.key
```

Re-encrypts every stored credential — instance passwords, the Prowlarr and TMDB keys,
upload announce URLs, tracker site accounts and their sessions — under a new key in one
transaction. Refuses to run
while `serve` holds the database, and prints the new key's fingerprint so the config
change can be verified.

### `tm doctor`

```console
$ tm doctor
```

One command to answer "why isn't this working": config validity, database reachability
and schema version, disk space, every instance's login/version/torrent-count, Prowlarr
health, unattributed announce hosts, torrents with no tracker, stale rows, clock skew
against instances. Human-readable by default, `-o json` for monitoring. Exits non-zero if
anything is broken, `2` if only warnings.

### `tm demo seed`

```console
$ tm demo seed [--instances 3] [--torrents 40]
```

Fills the database with fake instances, trackers, policies, categories and torrents —
including an unregistered handful and a deliberate cross-seed — so the UI can be
exercised without five real seedboxes. The instances are created **disabled**, so
nothing tries to reach a host that does not exist.

It also backfills 72 hours of hourly rollups so the homepage's chart has a shape to
draw. The backfill works *backwards* from each instance's real totals, so the newest
invented hour equals what the torrents actually say: an unrelated ramp would leave a
cliff at the current hour the moment the maintenance loop folds in the real figures,
which looks like a charting bug and is not one.

### `tm version`

Version, commit, Python version, and the schema version this build expects.

## Output

`--output table` is aligned, coloured when the terminal supports it, and truncates long
names to fit the width. `--output json` emits the same structures the API returns — one
array, not NDJSON, so `jq` works without flags. `--output csv` writes a header row and
quotes correctly, for spreadsheets.

Logs go to **stderr**, data to **stdout**, always. `tm torrent list -o json | jq` works
with `--log-level debug` still set.

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | Success |
| `1` | General failure |
| `2` | Warnings only — `doctor` found nothing broken, `upload prepare` has caveats, or a multi-instance action partly succeeded |
| `3` | Configuration or validation error, including "no such instance/tracker/torrent" |
| `4` | Authentication failure against an instance or Prowlarr |
| `5` | Instance unreachable |
| `130` | Interrupted |
