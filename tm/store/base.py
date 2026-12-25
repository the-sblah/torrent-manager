"""The SQLite database.

This package is the only one in the project that contains SQL: handlers
never see a connection. That rule is what keeps the query surface auditable
and it is worth defending when adding code here.

Concurrency model. SQLite tolerates many readers and one writer. The Go
build leaned on ``database/sql``'s pool plus ``busy_timeout``; this keeps
the same shape — a small pool of ``aiosqlite`` connections, each of which
runs its statements on its own thread — and adds one thing Go did not have:
write transactions open with ``BEGIN IMMEDIATE``. A deferred transaction
that starts by reading and later writes has to upgrade its lock, and two of
those can deadlock until ``busy_timeout`` expires. Taking the write lock up
front turns that into a short wait instead.
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
import time
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiosqlite

from tm import logging as tm_logging
from tm.secret import Box


class NotFoundError(Exception):
    """Returned by every single-row lookup that misses."""


class DuplicateError(Exception):
    """A uniquely-named row already exists.

    Separate from a raw constraint message so callers can report "that name
    is taken" rather than leaking SQLite's wording into the UI.
    """


class StoreError(Exception):
    """Anything else the database refuses to do."""


class InvalidError(Exception):
    """A write the data model does not allow, and the caller could fix.

    Raised before SQL is reached wherever the store can tell, so the caller
    gets a sentence rather than a constraint name. The schema enforces the
    same rules with triggers, for writes that do not come through here.
    """


def is_unique_violation(err: BaseException) -> bool:
    """Whether an error is a UNIQUE constraint failure.

    The driver exposes no typed error for this, so the message is matched —
    narrowly, and only to improve the wording.
    """
    return "UNIQUE constraint failed" in str(err)


def now() -> int:
    """Seconds since the epoch, as every timestamp column stores it."""
    return int(time.time())


def monotonic() -> float:
    """Seconds that only ever go up, for how long something has waited."""
    return time.monotonic()


def placeholders(count: int) -> str:
    """Render *count* SQL placeholders, e.g. ``?,?,?``.

    Every variable-length IN clause goes through here rather than being
    built by string concatenation at the call site, which is what keeps the
    query surface injection-free.
    """
    if count < 1:
        raise StoreError("placeholders: need at least one")
    return ",".join("?" * count)


def split_tags(value: str) -> list[str]:
    """Turn qBittorrent's comma-separated tag string into a list."""
    if not value.strip():
        return []
    return [tag.strip() for tag in value.split(",") if tag.strip()]


# ── Migrations ───────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    name: str
    sql: str


_MIGRATION_NAME = re.compile(r"^(\d+)_.*\.sql$")


def load_migrations() -> list[Migration]:
    """Read the numbered schema files that ship inside the package."""
    out: list[Migration] = []
    for entry in resources.files("tm.migrations").iterdir():
        if not entry.is_file() or not entry.name.endswith(".sql"):
            continue
        match = _MIGRATION_NAME.match(entry.name)
        if not match:
            raise StoreError(f"migration {entry.name}: expected NNNN_name.sql")
        out.append(Migration(version=int(match.group(1)), name=entry.name, sql=entry.read_text()))
    out.sort(key=lambda m: m.version)
    return out


@dataclass(frozen=True, slots=True)
class SchemaStatus:
    applied: int
    available: int
    pending: list[str]


# ── The store ────────────────────────────────────────────────────────────


class StoreBase:
    """The database handle, its connection pool, and the monotonic revision
    counter that SSE clients use to detect a missed window."""

    def __init__(
        self,
        path: str,
        *,
        busy_timeout: float = 5.0,
        pool_size: int = 8,
        box: Box | None = None,
    ) -> None:
        self.path = path
        self.box = box
        self._busy_timeout = busy_timeout
        self._pool_size = max(1, pool_size)
        self._pool: asyncio.LifoQueue[aiosqlite.Connection] = asyncio.LifoQueue()
        self._all: list[aiosqlite.Connection] = []
        self._write_lock = asyncio.Lock()
        self._log = tm_logging.get("store")
        self._closed = False

        # Writes held back for a while; see tm.store.deferred. By instance,
        # then infohash.
        self._live: dict[int, dict[str, Any]] = {}
        self._trackers_read: dict[tuple[int, str], int] = {}
        self._clocks_written = monotonic()
        #: The last history point of each torrent, by instance: a new one is
        #: stored only if it differs.
        self._sampled: dict[int, dict[str, tuple[Any, ...]]] = {}
        #: When each instance was created, to tell one from the next that
        #: SQLite gives the same id.
        self._instances_created: dict[int, int] = {}

        # Seeded from the wall clock so it keeps increasing across restarts;
        # a client reconnecting with an old id gets a resync rather than a
        # silently incomplete stream.
        self._revision = int(time.time() * 1000)

    # ── Lifecycle ────────────────────────────────────────────────────────

    @classmethod
    async def open(
        cls,
        path: str,
        *,
        busy_timeout: float = 5.0,
        pool_size: int = 8,
        box: Box | None = None,
        migrate: bool = True,
    ) -> Any:
        """Open (creating if needed) the database and apply pending migrations.

        Pass ``migrate=False`` for ``tm migrate --status`` and read-only
        inspection, which must not change a database they are reporting on.
        """
        store = cls(path, busy_timeout=busy_timeout, pool_size=pool_size, box=box)
        await store._connect()
        if migrate:
            try:
                await store.migrate()
            except Exception:
                await store.close()
                raise
        return store

    async def _connect(self) -> None:
        parent = Path(self.path).parent
        if str(parent) not in ("", "."):
            parent.mkdir(parents=True, exist_ok=True)

        for index in range(self._pool_size):
            conn = await aiosqlite.connect(self.path, isolation_level=None)
            conn.row_factory = sqlite3.Row
            await self._apply_pragmas(conn, first=index == 0)
            for name, function in self._sql_functions().items():
                await conn.create_function(name, -1, function)
            self._all.append(conn)
            self._pool.put_nowait(conn)

    async def _apply_pragmas(self, conn: aiosqlite.Connection, *, first: bool) -> None:
        # journal_mode is a property of the database file, not the
        # connection, so only the first connection needs to set it — but
        # setting it again is harmless and keeps the code honest.
        await conn.execute(f"PRAGMA busy_timeout = {int(self._busy_timeout * 1000)}")
        if first:
            # Before WAL: auto_vacuum only takes on a database with nothing
            # in it yet, and switching to WAL writes the header. On an
            # existing database it is a no-op, which is what it should be.
            await conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
            await conn.execute("PRAGMA journal_mode = WAL")
        await conn.execute("PRAGMA synchronous = NORMAL")
        await conn.execute("PRAGMA foreign_keys = ON")

    async def close(self) -> None:
        """Write what is still held in memory and release the pool,
        checkpointing the WAL on the way out."""
        if self._closed:
            return
        try:
            await self.persist(everything=True)
        except Exception as err:  # the next poll reads it again
            self._log.warning("writing held data on close", error=str(err))
        self._closed = True
        if not self._all:
            return

        # Order matters. wal_checkpoint(TRUNCATE) needs an exclusive lock, so
        # every other pooled connection has to be gone before it runs —
        # otherwise it waits out the full busy_timeout on every shutdown and
        # then gives up without truncating anything.
        last, rest = self._all[0], self._all[1:]
        for conn in rest:
            with suppress(Exception):
                await conn.close()
        try:
            await last.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except Exception as err:  # a failed checkpoint must not mask a real error
            self._log.debug("wal checkpoint failed", error=str(err))
        with suppress(Exception):
            await last.close()
        self._all.clear()

    async def __aenter__(self) -> Any:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    # ── Connections ──────────────────────────────────────────────────────

    @asynccontextmanager
    async def _conn(self) -> AsyncIterator[aiosqlite.Connection]:
        if self._closed:
            raise StoreError("store: database is closed")
        conn = await self._pool.get()
        try:
            yield conn
        finally:
            self._pool.put_nowait(conn)

    @asynccontextmanager
    async def transaction(
        self, committed: Callable[[], None] = lambda: None
    ) -> AsyncIterator[aiosqlite.Connection]:
        """Run a write transaction, then *committed*, for what follows from it
        in memory.

        ``BEGIN IMMEDIATE`` takes the write lock up front rather than
        upgrading mid-transaction, which is what turns two concurrent
        read-then-write transactions from a deadlock into a short wait.
        """
        async with self._write_lock, self._conn() as conn:
            try:
                await conn.execute("BEGIN IMMEDIATE")
                yield conn
                try:
                    await conn.execute("COMMIT")
                except asyncio.CancelledError:
                    # Only the wait for it ends: the connection's thread has
                    # it by now, and commits.
                    committed()
                    raise
                committed()
            except BaseException:
                # The COMMIT itself can fail too. Whatever failed, the
                # connection goes back to the pool out of any transaction:
                # left in one, it would hold the write lock for good.
                await self._roll_back(conn)
                raise

    @staticmethod
    async def _roll_back(conn: aiosqlite.Connection) -> None:
        """End the transaction a connection is in, or is about to be in.

        A cancelled caller stops waiting for its statement, but the
        connection's thread still runs it: ``in_transaction`` says no while
        a BEGIN waits for the lock. The thread takes statements in order, so
        a ROLLBACK sent whatever it says comes after that BEGIN.
        """
        try:
            await conn.execute("ROLLBACK")
        except sqlite3.OperationalError as err:
            if "no transaction is active" not in str(err):
                raise

    # ── Query helpers ────────────────────────────────────────────────────

    async def fetch_all(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        async with self._conn() as conn, conn.execute(sql, params) as cursor:
            return list(await cursor.fetchall())

    async def fetch_one(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        async with self._conn() as conn, conn.execute(sql, params) as cursor:
            return await cursor.fetchone()

    async def fetch_value(self, sql: str, params: Sequence[Any] = (), default: Any = None) -> Any:
        row = await self.fetch_one(sql, params)
        if row is None or row[0] is None:
            return default
        return row[0]

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        """Run one statement in its own transaction; return rows affected."""
        async with self.transaction() as conn:
            cursor = await conn.execute(sql, params)
            return cursor.rowcount

    async def run_pragma(self, pragma: str) -> None:
        """Run a maintenance pragma to completion, outside any transaction.

        Some — ``incremental_vacuum`` — do their work one step at a time,
        a row per step, and stop where their result stops being read."""
        async with self._write_lock, self._conn() as conn, conn.execute(pragma) as cursor:
            await cursor.fetchall()

    async def execute_many(self, sql: str, rows: Iterable[Sequence[Any]]) -> None:
        async with self.transaction() as conn:
            await conn.executemany(sql, list(rows))

    # ── Revision ─────────────────────────────────────────────────────────

    @property
    def revision(self) -> int:
        """The current store revision."""
        return self._revision

    def bump_revision(self) -> int:
        """Advance the counter and return the new value.

        The event loop is single-threaded, so this needs no lock — the Go
        build used an atomic because goroutines are not.
        """
        self._revision += 1
        return self._revision

    if TYPE_CHECKING:
        # Declared here so one mixin can call another's method without the
        # type checker losing sight of the composed class. Every
        # implementation lives in its own mixin; none of these bodies exist
        # at runtime.
        async def prune_orphan_content(self) -> int: ...
        async def prune_orphan_drafts(self) -> int: ...
        async def list_instances(self, *, totals: bool = ...) -> list[Any]: ...
        async def _attach_cross_seed(self, items: list[Any]) -> None: ...
        def _sql_functions(self) -> dict[str, Any]: ...
        def _hold_trackers_read(self, ref: Any) -> None: ...
        async def persist(self, *, everything: bool = ...) -> None: ...
        def _hold_live(self, instance_id: int, torrents: Sequence[Any]) -> list[Any]: ...
        def _hold_written(self, instance_id: int, torrents: Iterable[Any]) -> None: ...
        def _drop_held(self, instance_id: int, hashes: Iterable[str]) -> None: ...
        def _write_next_reports(self, instance_id: int) -> None: ...
        def _note_instances(self, created: dict[int, int]) -> None: ...
        def forget_held(self, instance_id: int) -> None: ...
        def _with_live(self, t: Any) -> Any: ...
        async def releases_by_id(self, ids: Sequence[int]) -> list[Any]: ...
        async def tracker_accounts(self) -> dict[int, Any]: ...
        async def latest_site_stats(self) -> dict[int, Any]: ...
        async def ratio_estimate(self, tracker_id: int, reading: Any) -> Any: ...
        async def get_tracker_account(
            self, tracker_id: int, *, open_secrets: bool = ...
        ) -> Any: ...
        async def get_tmdb(self) -> Any: ...
        async def site_identity(self) -> Any: ...
        async def upload_template(self, slug: str) -> Any: ...
        async def assign_releases(
            self, release_ids: Sequence[int], sub_id: int, *, placed_by: str = ...
        ) -> Any: ...

    # ── Migrations ───────────────────────────────────────────────────────

    async def schema_version(self) -> int:
        await self.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
        return int(await self.fetch_value("SELECT MAX(version) FROM schema_version", default=0))

    async def schema_status(self) -> SchemaStatus:
        """Report the applied and available schema versions."""
        all_migrations = load_migrations()
        available = all_migrations[-1].version if all_migrations else 0
        applied = await self.schema_version()
        pending = [m.name for m in all_migrations if m.version > applied]
        return SchemaStatus(applied=applied, available=available, pending=pending)

    async def migrate(self) -> list[str]:
        """Apply every migration newer than the recorded version, each in
        its own transaction. Returns the names applied.

        It refuses to run against a database created by a newer build:
        proceeding would corrupt data, and forward-only means recovery is
        restore-from-backup, which is one file copy.
        """
        all_migrations = load_migrations()
        current = await self.schema_version()
        available = all_migrations[-1].version if all_migrations else 0

        if current > available:
            raise StoreError(
                f"database schema is version {current} but this build only knows "
                f"{available}: downgrade not supported, restore from backup"
            )

        applied: list[str] = []
        for migration in all_migrations:
            if migration.version <= current:
                continue
            self._log.info(
                "applying migration", version=migration.version, migration=migration.name
            )
            try:
                await self._apply(migration)
            except Exception as err:
                raise StoreError(f"migration {migration.name}: {err}") from err
            applied.append(migration.name)
        return applied

    async def _apply(self, migration: Migration) -> None:
        # The transaction has to live *inside* the script rather than around
        # it. sqlite3's executescript() issues a COMMIT before it runs, so an
        # outer BEGIN would be closed before the first statement — and the
        # statements cannot be split on ";" and run one at a time either,
        # because 0002 defines triggers whose BEGIN...END bodies contain
        # semicolons. Letting SQLite parse the whole thing is the only way to
        # keep a migration atomic with the version row that records it.
        script = (
            "BEGIN IMMEDIATE;\n"
            f"{migration.sql}\n"
            f"INSERT INTO schema_version (version) VALUES ({int(migration.version)});\n"
            "COMMIT;"
        )
        async with self._write_lock, self._conn() as conn:
            try:
                await conn.executescript(script)
            except BaseException:
                # A failed script leaves the transaction open; without this
                # the connection returns to the pool holding the write lock.
                with suppress(Exception):
                    await conn.execute("ROLLBACK")
                raise
