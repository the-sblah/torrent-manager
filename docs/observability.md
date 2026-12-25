# Observability

Three surfaces: structured logs, Prometheus metrics, and `tm doctor`. Between them, the
question "is this working, and if not, which of the five instances is the problem?" should
be answerable without attaching a debugger.

## Logging

[structlog](https://www.structlog.org/), structured, JSON to stderr in production and
human-readable console output on a TTY (`log.format: auto`).

### Conventions

- One logger is built at startup and passed down. Sub-loggers are derived with `.With()`
  so context accumulates rather than being re-typed at each call site:

  ```go
  log := base.With().Str("component", "poller").
                     Int("instance", inst.ID).
                     Str("instance_name", inst.Name).Logger()
  ```

- **Standard fields.** `component` on every log line; `instance`/`instance_name` in
  anything instance-scoped; `request_id` on every HTTP line; `hash` (truncated to 8 chars
  for readability) on torrent-scoped lines; `duration_ms` on anything timed.
- **Errors carry the error**, via `.Err(err)`, never interpolated into the message.
- **Messages are short, lowercase, and constant** — `"poll failed"`, not
  `fmt.Sprintf("poll for %s failed after %d tries", …)`. Variables belong in fields, where
  they can be queried.
- **No secrets.** Passwords, API keys, session tokens and announce URLs never reach a log
  line; announce URLs are logged as host only. A `secret.Redact` helper wraps values that
  must be mentioned at all.

### Levels

| Level | Used for |
| --- | --- |
| `trace` | Per-request HTTP against instances, raw `sync/maindata` sizes, SSE fan-out |
| `debug` | Poll cycles, delta counts, cache hits, attribution decisions |
| `info` | Startup, shutdown, config resolution, instance state transitions, every write action |
| `warn` | Retries, backoff, an instance going unreachable, Prowlarr sync failures, failed logins |
| `error` | Unrecoverable per-operation failures: migration failure, DB write failure, panic recovery |

Anything happening on every poll cycle for every instance is `debug` or below, so `info`
stays readable at five instances and a 3-second interval. A recurring failure logs at
`warn` on transition and then at most once a minute while it persists — a permanently
broken instance should not produce a gigabyte of identical lines overnight.

### HTTP requests

One line per request at `info` (or `debug` for polling-ish endpoints such as `/events`
keepalives): method, path (route pattern, not the raw URL, so hashes do not explode
cardinality), status, duration, bytes, `request_id`. The id is generated per request,
returned in an `X-Request-Id` header, and included in the error envelope, so a user-visible
error can be traced to its line.

## Metrics

Prometheus text format at `/metrics`, on the main listener by default or on its own
(`metrics.listen`). Enabled by default; `metrics.require_auth` gates it behind the session
when it shares the main listener.

Instance labels use the instance **name**, not id, so a dashboard survives a database
rebuild. Nothing is labelled by infohash or torrent name — that is unbounded cardinality
and the fastest way to make Prometheus fall over.

### Application

```
tm_build_info{version,commit,go_version}                          gauge
tm_up                                                              gauge
tm_start_time_seconds                                              gauge
```

### Instances and polling

```
tm_instance_up{instance}                                           gauge   1 | 0
tm_instance_poll_duration_seconds{instance}                        histogram
tm_instance_poll_total{instance,result}                            counter  result=ok|error|auth_error
tm_instance_poll_full_resync_total{instance}                       counter
tm_instance_last_success_timestamp_seconds{instance}               gauge
tm_instance_api_version_info{instance,api_version,app_version}     gauge
```

`tm_instance_up` is the alert that matters. `poll_full_resync_total` climbing means `rid`
keeps resetting — usually a flapping connection or a restarting instance, and worth
noticing because full resyncs are expensive.

### Torrents

```
tm_torrents{instance,state_group}                                  gauge
tm_torrents_by_tracker{tracker,risk}                               gauge
tm_torrent_bytes{instance}                                         gauge
tm_uploaded_bytes{instance}                                        gauge
tm_downloaded_bytes{instance}                                      gauge
tm_transfer_speed_bytes{instance,direction}                        gauge
tm_unregistered_torrents{instance}                                 gauge
tm_stale_torrents{instance}                                        gauge
```

`tm_uploaded_bytes` and `tm_downloaded_bytes` are **gauges, not counters**, despite
being cumulative: the value is whatever the instance reports, and that resets when a
torrent is rechecked or removed, or when qBittorrent's own statistics are cleared. A
counter would make Prometheus interpret every such reset as a wraparound. Use
`delta()` over these rather than `rate()`.

`state_group` is the coarse bucket (`downloading`, `seeding`, `paused`, `checking`,
`errored`), not the raw qBittorrent state — five series per instance rather than fifteen.

### Actions and API

```
tm_action_total{action,result}                                     counter  result=ok|partial|error
tm_action_duration_seconds{action}                                 histogram
tm_http_requests_total{route,method,status}                        counter
tm_http_request_duration_seconds{route,method}                     histogram
tm_sse_clients                                                     gauge
tm_sse_events_total{event}                                         counter  torrents: only while a page is open
tm_sse_dropped_clients_total                                       counter
tm_auth_failures_total                                             counter
```

### Content identity

```
tm_content_scanned_total{result}                                   counter  ok|retry|unsupported
tm_content_torrents{status}                                        gauge
tm_content_scan_pending                                            gauge
tm_content_scan_paused                                             gauge
tm_content_scan_sweep                                              gauge
tm_content_groups                                                  gauge
tm_content_export_duration_seconds                                 histogram
```

`tm_content_scan_pending` falling to zero is the first sweep finishing.
`tm_content_scan_paused` stuck at 1 is the usual explanation for groups that never
appear.

### Prowlarr and storage

```
tm_prowlarr_up                                                     gauge
tm_prowlarr_sync_timestamp_seconds                                 gauge
tm_prowlarr_search_duration_seconds                                histogram
tm_prowlarr_search_total{result}                                   counter
tm_db_size_bytes                                                   gauge
tm_maintenance_last_run_timestamp_seconds                          gauge
tm_maintenance_rows_pruned_total{table}                            counter
```

Per-query timing is deliberately not exported. Every query runs against a local SQLite
file in single-digit milliseconds, so the series would cost cardinality and tell you
nothing that `tm_http_request_duration_seconds` does not.

### Alerts worth having

| Condition | Why |
| --- | --- |
| `tm_instance_up == 0` for 5m | An instance is down or credentials broke |
| `time() - tm_instance_last_success_timestamp_seconds > 300` | Polling stalled without an explicit error |
| `increase(tm_torrents_by_tracker{risk="breached"}[1h]) > 0` | A tracker obligation was just missed |
| `tm_unregistered_torrents > 0` | Dead torrents taking up disk |
| `tm_content_scan_paused == 1` for 24h | The content scan was paused and forgotten |
| `rate(tm_auth_failures_total[15m]) > 0.1` | Someone is guessing at the login |
| `tm_db_size_bytes` growth | Retention not pruning as expected |

## Health

```http
GET /api/v1/healthz     unauthenticated; 200 when the process is alive and the DB responds
GET /api/v1/readyz      200 when migrations are applied and at least one instance has polled
```

`healthz` deliberately does **not** depend on instance reachability — an orchestrator
should not restart the service because a remote seedbox rebooted. Instance health is what
`tm_instance_up` and the UI's status dots are for.

## Tracing

Not in v1. The spans that would matter (poll cycle, action fan-out, Prowlarr search) are
already covered by histograms and `request_id`-correlated logs at this scale. If it is
added later it will be OpenTelemetry, off by default, configured in the bootstrap tier.
