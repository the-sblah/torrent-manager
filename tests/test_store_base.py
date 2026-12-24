"""Opening, migrating and the connection pool.

The migration runner is forward-only and there is a 109 MB production
database out there, so the tests that matter most here are the ones about
refusing to do something irreversible.
"""

from __future__ import annotations

import asyncio
import sqlite3

import pytest

from tm.store import Store, StoreError, load_migrations, split_tags


@pytest.fixture
async def store(tmp_path):
    async with await Store.open(str(tmp_path / "tm.db")) as st:
        yield st


# ── Migrations ───────────────────────────────────────────────────────────


def test_migrations_are_numbered_contiguously_from_one() -> None:
    """A gap means a migration was deleted, which forward-only cannot
    survive: databases at the missing version would never catch up."""
    versions = [m.version for m in load_migrations()]
    assert versions == list(range(1, len(versions) + 1)), versions


def test_migrations_are_sorted_by_version() -> None:
    versions = [m.version for m in load_migrations()]
    assert versions == sorted(versions)


async def test_open_applies_every_migration(tmp_path) -> None:
    async with await Store.open(str(tmp_path / "tm.db")) as st:
        status = await st.schema_status()
    assert status.applied == status.available
    assert status.pending == []


async def test_migrate_is_idempotent(store: Store) -> None:
    assert await store.migrate() == []


async def test_open_without_migrate_leaves_the_database_alone(tmp_path) -> None:
    """`tm migrate --status` must not change a database it is reporting on."""
    path = str(tmp_path / "tm.db")
    async with await Store.open(path, migrate=False) as st:
        status = await st.schema_status()
        assert status.applied == 0
        assert len(status.pending) == status.available


async def test_refuses_a_database_from_a_newer_build(tmp_path) -> None:
    """Proceeding would corrupt data, so this must fail loudly."""
    path = str(tmp_path / "tm.db")
    async with await Store.open(path):
        pass
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO schema_version (version) VALUES (9999)")
    conn.commit()
    conn.close()

    with pytest.raises(StoreError, match="downgrade not supported"):
        await Store.open(path)


async def test_a_failing_migration_leaves_no_partial_schema(tmp_path, monkeypatch) -> None:
    """Each migration runs in its own transaction; a broken one must roll
    back rather than leave half a schema behind."""
    from tm.store import base

    real = base.load_migrations

    def broken():
        out = list(real())
        out.append(base.Migration(version=9999, name="9999_broken.sql", sql="NOT SQL AT ALL;"))
        return out

    monkeypatch.setattr(base, "load_migrations", broken)
    path = str(tmp_path / "tm.db")
    with pytest.raises(StoreError, match="9999_broken"):
        await Store.open(path)

    # The good migrations stuck; the broken one did not record a version.
    async with await Store.open(path, migrate=False) as st:
        assert await st.schema_version() == len(real())


# ── Pragmas ──────────────────────────────────────────────────────────────


async def test_wal_and_foreign_keys_are_on(store: Store) -> None:
    assert (await store.fetch_value("PRAGMA journal_mode")).lower() == "wal"
    assert await store.fetch_value("PRAGMA foreign_keys") == 1


async def test_foreign_keys_are_enforced_on_every_pooled_connection(store: Store) -> None:
    """A pragma set on one connection says nothing about the other seven,
    and a cascade that silently does not fire is a data-corruption bug."""
    for _ in range(16):
        assert await store.fetch_value("PRAGMA foreign_keys") == 1


async def test_fts5_is_available(store: Store) -> None:
    """The Go build linked a pure-Go SQLite with FTS5 compiled in. Python
    uses the system libsqlite3, so FTS5 is a deployment property now — and
    search silently returning nothing is a bad way to find that out."""
    options = await store.fetch_all("PRAGMA compile_options")
    assert any("FTS5" in row[0].upper() for row in options), (
        "system libsqlite3 lacks FTS5; torrent search would not work"
    )


# ── Transactions and the pool ────────────────────────────────────────────


async def test_rollback_on_error(store: Store) -> None:
    with pytest.raises(RuntimeError):
        async with store.transaction() as conn:
            await conn.execute(
                "INSERT INTO trackers (slug, name, site_url, prowlarr_id, "
                "prowlarr_synced, created_at) VALUES ('x','X','',0,0,0)"
            )
            raise RuntimeError("boom")
    assert await store.fetch_value("SELECT COUNT(*) FROM trackers") == 0


async def test_commit_persists(store: Store) -> None:
    async with store.transaction() as conn:
        await conn.execute(
            "INSERT INTO trackers (slug, name, site_url, prowlarr_id, "
            "prowlarr_synced, created_at) VALUES ('x','X','',0,0,0)"
        )
    assert await store.fetch_value("SELECT COUNT(*) FROM trackers") == 1


async def test_concurrent_writers_serialise_without_deadlocking(store: Store) -> None:
    """BEGIN IMMEDIATE exists so two read-then-write transactions queue
    instead of deadlocking until busy_timeout expires."""

    async def insert(n: int) -> None:
        async with store.transaction() as conn:
            await conn.execute("SELECT COUNT(*) FROM trackers")
            await conn.execute(
                "INSERT INTO trackers (slug, name, site_url, prowlarr_id, "
                "prowlarr_synced, created_at) VALUES (?,?,'',0,0,0)",
                (f"t{n}", f"T{n}"),
            )

    await asyncio.wait_for(asyncio.gather(*(insert(n) for n in range(20))), timeout=15)
    assert await store.fetch_value("SELECT COUNT(*) FROM trackers") == 20


async def test_concurrent_reads_do_not_exhaust_the_pool(store: Store) -> None:
    async def read() -> int:
        return await store.fetch_value("SELECT 1")

    results = await asyncio.wait_for(asyncio.gather(*(read() for _ in range(64))), timeout=15)
    assert results == [1] * 64


async def test_use_after_close_is_a_clear_error(tmp_path) -> None:
    st = await Store.open(str(tmp_path / "tm.db"))
    await st.close()
    with pytest.raises(StoreError, match="closed"):
        await st.fetch_value("SELECT 1")


async def test_close_is_idempotent(tmp_path) -> None:
    st = await Store.open(str(tmp_path / "tm.db"))
    await st.close()
    await st.close()


async def test_a_failed_commit_leaves_no_transaction_open(store: Store, monkeypatch) -> None:
    """A COMMIT that fails must roll back. Left open, the connection kept
    the write lock and every write after it failed until a restart."""
    failed = False

    async def failing_execute(conn, sql, *args, **kwargs):
        nonlocal failed
        if sql == "COMMIT" and not failed:
            failed = True
            raise sqlite3.OperationalError("cannot commit transaction - SQL statements in progress")
        return await original(conn, sql, *args, **kwargs)

    import aiosqlite

    original = aiosqlite.Connection.execute
    monkeypatch.setattr(aiosqlite.Connection, "execute", failing_execute)
    with pytest.raises(sqlite3.OperationalError, match="in progress"):
        await store.execute("CREATE TABLE t (x INTEGER)")
    assert failed

    # Every connection is usable again, the one that failed included.
    for _ in range(8):
        await store.execute("CREATE TABLE IF NOT EXISTS t (x INTEGER)")
        await store.execute("INSERT INTO t VALUES (1)")


@pytest.mark.parametrize("cancels", [1, 2])
async def test_a_transaction_cancelled_while_it_waits_to_begin_is_rolled_back(
    tmp_path, cancels: int
) -> None:
    """A stop cancels the workers, some of them waiting for the lock. The
    connection's thread goes on waiting, and begins the transaction after
    its caller is gone: the lock stayed taken until a restart."""
    async with await Store.open(str(tmp_path / "tm.db"), pool_size=1) as store:
        await store.execute("CREATE TABLE t (x INTEGER)")
        other = sqlite3.connect(store.path, isolation_level=None)
        other.execute("BEGIN IMMEDIATE")
        waiting = asyncio.create_task(store.execute("INSERT INTO t VALUES (1)"))
        await asyncio.sleep(0.05)
        for _ in range(cancels):
            waiting.cancel()
            await asyncio.sleep(0.01)
        other.execute("ROLLBACK")
        with pytest.raises(asyncio.CancelledError):
            await waiting
        await store.execute("INSERT INTO t VALUES (2)")
        assert await store.fetch_value("SELECT SUM(x) FROM t") == 2
        other.execute("BEGIN IMMEDIATE")  # and nobody else is locked out
        other.close()


async def test_a_new_database_reclaims_space_incrementally(store: Store) -> None:
    """Set before WAL, or it never takes: the Go build's databases have it,
    and a database this build creates must too."""
    assert await store.fetch_value("PRAGMA auto_vacuum") == 2  # INCREMENTAL


async def test_pruning_a_large_free_list_leaves_the_store_writable(store: Store) -> None:
    """The nightly prune reclaims free pages with incremental_vacuum, which
    frees one page per step. Run inside a transaction and never read to its
    end, it made COMMIT fail — the night the server stopped writing."""
    await store.execute("CREATE TABLE ballast (b BLOB)")
    await store.execute_many("INSERT INTO ballast VALUES (?)", [(b"x" * 4000,) for _ in range(500)])
    await store.execute("DROP TABLE ballast")
    assert await store.fetch_value("PRAGMA freelist_count") > 100

    await store.prune(retain_samples=1, retain_rollups=1, retain_audit=1)
    assert await store.fetch_value("PRAGMA freelist_count") == 0, "the space was reclaimed"
    for _ in range(8):
        await store.execute("DELETE FROM sessions WHERE 0")


# ── Revision ─────────────────────────────────────────────────────────────


async def test_revision_increases(store: Store) -> None:
    first = store.revision
    assert store.bump_revision() == first + 1
    assert store.revision == first + 1


async def test_revision_is_seeded_from_the_clock(tmp_path) -> None:
    """It must keep increasing across restarts, or a client reconnecting
    with an old Last-Event-ID would be told it is up to date."""
    import time

    async with await Store.open(str(tmp_path / "a.db")) as st:
        assert st.revision > int(time.time() * 1000) - 60_000


# ── Helpers ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", []),
        ("   ", []),
        ("a", ["a"]),
        ("a,b", ["a", "b"]),
        ("a, b , c", ["a", "b", "c"]),
        ("a,,b", ["a", "b"]),
    ],
)
def test_split_tags(raw: str, expected: list[str]) -> None:
    assert split_tags(raw) == expected
