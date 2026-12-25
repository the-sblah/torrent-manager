# Development

## Toolchain

| Tool | Version | Why |
| --- | --- | --- |
| Python | 3.12+ | `match`, PEP 695 generics, `asyncio.TaskGroup` |
| SQLite | 3.35+ with FTS5 | Via the standard library's `sqlite3`; see the warning below |
| `ruff` | latest | Lint and format gate; the formatter of record |
| `mypy` | latest | Type gate, run over `tm/` |

Explicitly **not** required: Node.js, npm, any bundler. If a contribution needs one, the
answer is no — see [frontend.md](frontend.md).

> **FTS5 is a deployment property now.** The Go build linked a pure-Go SQLite with FTS5
> compiled in, so search could not fail to exist. Python's `sqlite3` links the *system*
> libsqlite3, so a distribution that ships it without FTS5 gives you a service where
> torrent search silently returns nothing. `tm doctor` checks for it explicitly, and a
> store test asserts it is present, so the failure is loud rather than mysterious.

## Dependencies

Kept small, and each one justified:

| Package | Purpose |
| --- | --- |
| `fastapi` + `uvicorn` | HTTP server and routing |
| `pydantic` | Request/response models and validation |
| `httpx` | Async client for qBittorrent and Prowlarr |
| `typer` | Command surface |
| `structlog` | Structured logging |
| `aiosqlite` | Async wrapper over the stdlib `sqlite3` |
| `pynacl` | XChaCha20-Poly1305 for stored credentials |
| `argon2-cffi` | argon2id for the login password |
| `publicsuffixlist` | eTLD+1 for announce-host attribution |
| `jinja2` | Upload description templates, rendered sandboxed |
| `prometheus-client` | Metrics |
| `sse-starlette`, `pyyaml` | Event stream, config parsing |

Standard library for everything else: `sqlite3`, `hashlib`, `hmac`, `secrets`,
`ipaddress`, `importlib.resources` for package data.

New dependencies need a line in the PR explaining what they replace and why the standard
library is not enough.

## Layout

```
tm/                 the application package
tm/cli/             command surface; one module per command group
tm/api/             HTTP routes, middleware, error envelope, static handler
tm/store/           the only SQL in the project; one module per subject area
tm/qbit/            qBittorrent client, connection pool, incremental view
tm/poller/          the polling, risk and maintenance workers
tm/content/         content identity keys and the scan
tm/upload/          prepared uploads: templates and assembly
tm/torrentfile/     bencode decode/encode and .torrent rewriting
tm/web/             frontend sources, shipped as package data
tm/migrations/      numbered SQL, shipped as package data
tools/jscheck.py    frontend parse check
tools/disk_writes.py  what polling costs: disk writes by table and cause, processor, memory
docs/               this documentation
tests/              the test suite
```

`Store` is composed from one mixin per subject area rather than being one very long
class, which keeps each file about the size of the file it replaced. Cross-mixin calls
are declared once on `StoreBase` under `TYPE_CHECKING`, so the type checker sees the
composed class without a scattering of `type: ignore`.

## Common tasks

```console
$ make venv                     # create .venv and install with dev extras
$ make run                      # tm serve
$ make test                     # pytest
$ make lint                     # ruff check
$ make typecheck                # mypy
$ make fmt                      # ruff format + fix
$ make jscheck                  # parse the frontend module graph
$ make check                    # everything CI runs
```

Each target is a plain `python`, `pytest`, `ruff` or `mypy` command — the `Makefile` is a
convenience, never a requirement.

## Testing

**Unit tests** cover pure logic with no I/O: policy evaluation, content-identity keys,
announce-host attribution, the incremental view's delta merge, bencode, template
rendering, formatting. These should be fast and numerous.

**Store tests** run against a real SQLite database in a temp file (not `:memory:` — WAL
behaviour and the busy timeout are part of what is being tested). Each test gets a fresh
database with migrations applied, so migrations are exercised on every run.

**Client tests** run against an `httpx.MockTransport` that emulates a real instance, so
the suite needs no sockets. This is where version differences get pinned: the fake
answers both the pre-5.0 `pause`/`resume` and the 5.0+ `stop`/`start` endpoint sets, and
the client's version probe is tested against both.

**API tests** drive the real ASGI app through `httpx.ASGITransport`, asserting on
response *shape* rather than Python objects — the frontend only ever sees JSON, so that
is what the contract is.

**What to test carefully**, because this is where the real bugs live:

- The delta merge — a partial update that omits a field, a `full_update` arriving
  mid-stream, an `rid` reset, an unchanged resend.
- Action fan-out partial failure — one instance down, the others fine, and both halves
  reported.
- Policy edge cases — the ratio-or-time alternative, `min_ratio: 0` meaning "zero is
  enough" rather than "not tracked", a torrent added before a policy existed.
- Path validation — `allowed_paths` against `../` traversal, and `/data2` not passing a
  `/data` prefix.
- Concurrent writers — `serve` polling while `tm torrent action` runs.
- What the store holds in memory — `tests/test_deferred.py` runs a day next to a store
  that writes everything at once, and every page must read the same.

**What polling costs** is measured by `python -m tools.disk_writes`: a simulated hour
against a synthetic instance, with the bytes SQLite writes per table and per cause, the
processor time and the memory. Run it before and after a change to anything the poller does.
A small version of it is a test.

**Contract tests** (`tests/test_api_contract.py`) read the field names out of the
frontend source and assert the API supplies them. The frontend is unchanged from the Go
build, so it *is* the specification, and a test that restates the field list by hand only
records what the author believed. Two checks are whole-surface rather than per-endpoint:
every `(verb, path)` the JS calls must be registered, and the same for `login.html`,
which is not a module and so is missed by a sweep of `js/`.

**Parity against the Go build** is `python -m tools.parity`, the check the rewrite was
accepted against. It runs both builds against byte-identical copies of one seeded
database and diffs every endpoint's JSON — shape and value, successes and failures.
Intentional differences are listed in the tool with the reason for each, so it exits 0
only when nothing else differs; the module docstring has the full recipe. It found, among
others, a `/content/scan` missing the two fields the banner reads, an `/auth/status` key
that made a fresh install show an unusable login form, and FastAPI's default validation
handler echoing a submitted password back in the response body.

**Frontend checks** are `make jscheck`, which walks the module graph from `main.js` and
parses every file with tree-sitter. It reports syntax errors, imports that resolve to
nothing, bare specifiers that would 404 in a browser, and modules nothing reaches. It
needs no JavaScript runtime, so it works anywhere the project installs.

## Style

- Exceptions carry context (`f"polling {name}: {err}"`) and are handled or raised, never
  logged-and-raised — that double-reports.
- Every outbound call has a timeout.
- Public names get docstrings; the package is internal, the reader is not.
- No module-level mutable state and no global logger; `structlog.get_logger()` is bound
  per component.
- A comment says *why*, not what. If the code needs explaining, the explanation belongs
  in the comment rather than in a commit message nobody will find.

## Commits and releases

Conventional commits (`feat:`, `fix:`, `doc:`, `refactor:`, `test:`, `chore:`), as the
existing history already does. Tags are `vMAJOR.MINOR.PATCH`.

A release is `pip install .`, which installs the `tm` console script with the frontend
and migrations inside the wheel as package data. Unlike the Go build there is no
single-file binary; if you want one, PyInstaller over `tm/__main__.py` works and is the
obvious addition.

### Releasing

A release is a tag, and nothing else: no commit bumps a version first. Pushing
`vX.Y.Z` to GitHub runs `.github/workflows/release.yml`:

1. **Check.** The tag's version is stamped into the package
   (`python -m tools.stamp_version vX.Y.Z` writes it into `tm/__init__.py` and
   `pyproject.toml`), then `make check` runs. A failure publishes nothing.
2. **Image.** `ghcr.io/<owner>/torrent-manager` for `linux/amd64` and `linux/arm64`,
   tagged `X.Y.Z`, `X.Y`, `X` (not for 0.x) and `latest`, labelled with the commit;
   `tm version` in it says `X.Y.Z` and the commit.
3. **GitHub release** for the tag, once the image is pushed: the wheel and the source
   archive attached, the `docker pull` line, and every commit since the previous
   `v*.*.*` tag.

```console
$ git tag v0.6.1 && git push github v0.6.1
```

The version in the source is a placeholder between releases; a build from a checkout
says `0.1.0`.

The `Dockerfile` builds the wheel into a virtualenv and copies only that into a slim
Python image; `.dockerignore` is an allowlist — `pyproject.toml`, `README.md` and `tm/` —
so a local `tm.db`, its key or a backup can never be built into an image.
`docker build -t tm .` builds the same image locally.
