"""What the store holds back from the disk, and what it must not.

Two promises are pinned here. Nobody reading through the store can tell
that anything is held: the equivalence test runs a day next to a store that
writes everything at once, as this one used to. And nothing that decides
something is held: what a killed process loses, it reads again from the
instance at its next poll.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sqlite3
import subprocess
import sys
import textwrap
from collections.abc import AsyncIterator, Coroutine
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

import aiosqlite
import httpx
import pytest

from tests.conftest import PASSWORD
from tm import auth as tm_auth
from tm import secret
from tm.action import Dispatcher
from tm.api import Deps, create_app
from tm.config import Config
from tm.content import Scanner
from tm.indexer import Service as IndexerService
from tm.models import (
    CONTENT_OK,
    Content,
    Instance,
    Policy,
    Torrent,
    TorrentRef,
    TorrentTracker,
    Tracker,
    state_group,
)
from tm.poller import Maintenance, Poller, RiskRunner
from tm.poller import poller as poller_module
from tm.qbit import Pool
from tm.qbit.view import FIELD_MAP
from tm.sse import Hub
from tm.store import SAMPLE_BUCKET, SORT_COLUMNS, Filter, Store
from tm.store.deferred import CLOCKS_HOLD
from tm.upload import Service as UploadService
from tools import disk_writes


@pytest.fixture
def clock():
    clock = disk_writes.Clock()
    with clock.installed():
        yield clock


@pytest.fixture
async def box(store: Store) -> int:
    created = await store.create_instance(Instance(name="box", base_url="http://qb.test"))
    return created.id


def on_disk(store: Store, sql: str, *params: Any) -> list[tuple[Any, ...]]:
    """What another process, or this one after a crash, would read."""
    with closing(sqlite3.connect(store.path)) as conn:
        return conn.execute(sql, params).fetchall()


async def open_store(path: Path | str, **options: Any) -> Store:
    box = secret.Box(secret.generate_key())
    return await Store.open(str(path), box=box, **options)


def torrent(infohash: str = "a", **fields: Any) -> Torrent:
    defaults = {"name": f"Release.{infohash}", "size": 1000, "state": "uploading", "progress": 1.0}
    return Torrent(hash=infohash, **(defaults | fields))


async def cancelled_at_commit(
    monkeypatch: pytest.MonkeyPatch, write: Coroutine[Any, Any, None]
) -> None:
    """Cancel who asked for *write* while the COMMIT is under way. The
    connection's thread goes on with it."""
    task = asyncio.create_task(write)
    execute = aiosqlite.Connection.execute

    def cancelling(conn: aiosqlite.Connection, sql: str, *args: Any) -> Any:
        if sql == "COMMIT":
            asyncio.get_running_loop().call_soon(task.cancel)
        return execute(conn, sql, *args)

    with monkeypatch.context() as patch:
        patch.setattr(aiosqlite.Connection, "execute", cancelling)
        with pytest.raises(asyncio.CancelledError):
            await task


# ── Live columns ─────────────────────────────────────────────────────────


async def test_what_a_transfer_moves_is_read_back_at_once_and_written_later(
    store: Store, box: int
) -> None:
    await store.upsert_torrents(box, [torrent(seeding_time=10, uploaded=5)])
    await store.upsert_torrents(box, [torrent(seeding_time=13, uploaded=9, ratio=0.5)])

    counters = "SELECT seeding_time_s, uploaded, ratio FROM torrents"
    assert on_disk(store, counters) == [(10, 5, 0.0)]
    ref = TorrentRef(instance=box, hash="a")
    for t in (
        await store.get_torrent(ref),
        (await store.query_torrents(Filter())).items[0],
        (await store.torrents_by_hashes(box, ["a"]))[0],
        (await store.find_by_size(1000))[0],
    ):
        assert (t.seeding_time, t.uploaded, t.ratio) == (13, 9, 0.5)

    await store.persist()
    assert on_disk(store, counters) == [(13, 9, 0.5)]


async def test_the_clocks_are_written_less_often(clock, store: Store, box: int) -> None:
    """They move in every seeding torrent, all day long."""
    clocks = "SELECT seeding_time_s, eta_s FROM torrents"
    await store.upsert_torrents(box, [torrent(seeding_time=10, eta=90)])
    clock.now += 300
    await store.upsert_torrents(box, [torrent(seeding_time=310, eta=80)])
    await store.persist()
    assert on_disk(store, clocks) == [(10, 90)]
    t = await store.get_torrent(TorrentRef(instance=box, hash="a"))
    assert (t.seeding_time, t.eta) == (310, 80)

    clock.now += CLOCKS_HOLD
    await store.persist()
    assert on_disk(store, clocks) == [(310, 80)]
    await store.upsert_torrents(box, [torrent(seeding_time=311, eta=79)])
    await store.persist()
    assert on_disk(store, clocks) == [(310, 80)]
    await store.persist(everything=True)
    assert on_disk(store, clocks) == [(311, 79)]


async def test_a_state_of_the_same_group_and_a_download_under_way_wait(
    store: Store, box: int
) -> None:
    await store.upsert_torrents(
        box, [torrent("a"), torrent("b", state="downloading", progress=0.1)]
    )
    await store.upsert_torrents(
        box, [torrent("a", state="stalledUP"), torrent("b", state="stalledDL", progress=0.5)]
    )
    states = "SELECT state, progress FROM torrents ORDER BY infohash"
    assert on_disk(store, states) == [("uploading", 1.0), ("downloading", 0.1)]

    assert await store.distinct_values("state") == ["stalledDL", "stalledUP"]
    found = await store.query_torrents(Filter(states=["stalledUP", "downloading"]))
    assert [(t.hash, t.state, t.state_group) for t in found.items] == [
        ("a", "stalledUP", "seeding")
    ]
    by_progress = await store.query_torrents(Filter(sort="progress"))
    assert [(t.hash, t.progress) for t in by_progress.items] == [("b", 0.5), ("a", 1.0)]

    await store.persist()
    assert on_disk(store, states) == [("stalledUP", 1.0), ("stalledDL", 0.5)]


async def test_what_may_wait_does_not_take_the_write_lock(tmp_path: Path) -> None:
    """Hundreds of torrents are reported at every poll with only a clock or a
    speed that moved."""
    async with await open_store(tmp_path / "tm.db", busy_timeout=0.05) as store:
        box = (await store.create_instance(Instance(name="box", base_url="http://x.test"))).id
        await store.upsert_torrents(box, [torrent()])
        with closing(sqlite3.connect(store.path, isolation_level=None)) as other:
            other.execute("BEGIN IMMEDIATE")
            await store.upsert_torrents(box, [torrent(seeding_time=9, up_speed=7)])
            with pytest.raises(sqlite3.OperationalError):
                await store.upsert_torrents(box, [torrent(seeding_time=10, category="films")])
            other.execute("ROLLBACK")
        # What could not be written is not taken for written the next time.
        await store.upsert_torrents(box, [torrent(seeding_time=10, category="films")])
        assert on_disk(store, "SELECT category FROM torrents") == [("films",)]


@pytest.mark.parametrize("field", sorted({*FIELD_MAP.values(), "hash_v2"}))
async def test_a_change_to_any_field_is_read_back(store: Store, box: int, field: str) -> None:
    """One neither held nor compared would keep its first value for good."""
    changed = {int: 7, float: 0.25, str: "x", list: ["x"]}[type(getattr(torrent(), field))]
    await store.upsert_torrents(box, [torrent()])
    await store.upsert_torrents(box, [torrent(**{field: changed})])
    t = await store.get_torrent(TorrentRef(instance=box, hash="a"))
    assert getattr(t, field) == changed


@pytest.mark.parametrize(
    "change",
    [
        {"state": "pausedUP"},
        {"progress": 0.5},
        {"completion_on": 99},
        {"category": "films"},
        {"tags": ["keep"]},
        {"save_path": "/elsewhere"},
        {"name": "Renamed"},
        {"size": 2000},
        {"added_on": 7},
        {"hash_v2": "f" * 64},
    ],
    ids=lambda change: next(iter(change)),
)
async def test_any_other_change_is_durable_at_once(
    store: Store, box: int, change: dict[str, Any]
) -> None:
    columns = {"hash_v2": "infohash_v2"}
    await store.upsert_torrents(box, [torrent()])
    await store.upsert_torrents(box, [torrent(**change)])
    ((field, value),) = change.items()
    expected = ",".join(value) if isinstance(value, list) else value
    assert on_disk(store, f"SELECT {columns.get(field, field)} FROM torrents") == [(expected,)]


async def test_new_and_removed_torrents_are_durable_at_once(store: Store, box: int) -> None:
    await store.upsert_torrents(box, [torrent("a"), torrent("b", uploaded=3)])
    await store.delete_torrents(box, ["a"])
    assert on_disk(store, "SELECT infohash, uploaded FROM torrents") == [("b", 3)]


async def test_a_renamed_torrent_is_found_by_its_new_name(store: Store, box: int) -> None:
    await store.upsert_torrents(box, [torrent(name="Before.The.Change")])
    await store.upsert_torrents(box, [torrent(name="After.It")])
    assert (await store.query_torrents(Filter(query="Before"))).total == 0
    assert (await store.query_torrents(Filter(query="After"))).total == 1


async def test_a_recovered_instance_clears_the_stale_flag(store: Store, box: int) -> None:
    """Seen again is a change, though every column is as it was."""
    await store.upsert_torrents(box, [torrent()])
    await store.mark_instance_stale(box, True)
    await store.upsert_torrents(box, [torrent()])
    assert on_disk(store, "SELECT stale FROM torrents") == [(0,)]


async def test_a_row_read_just_before_a_write_agrees_with_itself(
    store: Store, box: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    await store.upsert_torrents(box, [torrent(state="uploading")])
    fetch_one = store.fetch_one

    async def written_meanwhile(sql: str, params: Any = ()) -> Any:
        row = await fetch_one(sql, params)
        await store.upsert_torrents(box, [torrent(state="stoppedUP")])
        return row

    monkeypatch.setattr(store, "fetch_one", written_meanwhile)
    t = await store.get_torrent(TorrentRef(instance=box, hash="a"))
    assert (t.state, t.state_group) == ("stoppedUP", "paused")


async def test_sums_see_the_counters_held(clock, store: Store, box: int) -> None:
    tracker = await store.upsert_tracker(Tracker(slug="hd", name="HD"))
    await store.add_tracker_host(tracker, "hd.example")
    await store.upsert_torrents(box, [torrent()])
    await store.set_torrent_trackers(
        TorrentRef(instance=box, hash="a"),
        [TorrentTracker(url="https://hd.example/a", host="hd.example", status=2)],
    )

    async def move(n: int) -> None:
        await store.upsert_torrents(
            box, [torrent(uploaded=n, downloaded=n, up_speed=n, dl_speed=n)]
        )

    await move(1)  # a first byte is not held
    await move(2)
    stats = await store.stats()
    assert (stats.uploaded, stats.downloaded, stats.up_speed, stats.dl_speed) == (2, 2, 2, 2)
    await move(3)
    instance = (await store.list_instances())[0]
    assert (instance.up_speed, instance.dl_speed) == (3, 3)
    await move(4)
    assert (await store.list_trackers())[0].uploaded == 4
    await move(5)
    await store.write_rollups()
    assert [p.uploaded for p in await store.rollups("instance", 0)] == [5]
    assert on_disk(store, "SELECT uploaded, downloaded FROM torrent_daily") == [(5, 5)]


# Not by tracker: these have none, and paging does not get past the NULLs.
@pytest.mark.parametrize("sort", sorted(set(SORT_COLUMNS) - {"tracker"}))
async def test_every_sort_pages_through_moving_counters(store: Store, box: int, sort: str) -> None:
    def batch(factor: int) -> list[Torrent]:
        return [
            torrent(
                f"{n:02d}",
                progress=(1 + n * factor % 8) / 10,
                dl_speed=n * factor % 7,
                up_speed=n * factor % 5,
                downloaded=n * factor % 11,
                uploaded=n * factor % 13,
                ratio=(n * factor % 17) / 4,
                eta=n * factor % 3,
                seeding_time=n * factor % 19,
            )
            for n in range(20)
        ]

    await store.upsert_torrents(box, batch(1))
    await store.upsert_torrents(box, batch(6))
    for prefix in ("", "-"):
        seen: list[Torrent] = []
        cursor = ""
        while len(seen) <= 20:
            page = await store.query_torrents(Filter(sort=prefix + sort, limit=6, cursor=cursor))
            seen += page.items
            cursor = page.next_cursor
            if not cursor:
                break
        assert len({t.hash for t in seen}) == len(seen) == 20
        attribute = {
            "state": "state_group",
            "completion": "completion_on",
            "instance": "instance_name",
        }.get(sort, sort)
        values = [getattr(t, attribute) for t in seen]
        assert values == sorted(values, reverse=bool(prefix))


async def test_ratio_filters_see_the_counters_held(store: Store, box: int) -> None:
    await store.upsert_torrents(box, [torrent(ratio=0.5)])
    await store.upsert_torrents(box, [torrent(ratio=1.5)])
    assert (await store.query_torrents(Filter(ratio_gt=1.0))).total == 1
    assert (await store.query_torrents(Filter(ratio_lt=1.0))).total == 0


async def test_the_risk_pass_judges_the_seeding_time_held(store: Store, box: int) -> None:
    tracker = await store.upsert_tracker(Tracker(slug="hd", name="HD"))
    await store.add_tracker_host(tracker, "hd.example")
    await store.set_policy(tracker, Policy(min_seed_time=100, hnr_window=10**10))
    base = {"downloaded": 1000, "added_on": 1_700_000_000}
    await store.upsert_torrents(box, [torrent(seeding_time=99, **base)])
    ref = TorrentRef(instance=box, hash="a")
    await store.set_torrent_trackers(
        ref, [TorrentTracker(url="https://hd.example/a", host="hd.example", status=2)]
    )
    runner = RiskRunner(store, Hub())
    await runner.once()
    assert (await store.get_torrent(ref)).risk == "watch"

    await store.upsert_torrents(box, [torrent(seeding_time=100, **base)])
    assert on_disk(store, "SELECT seeding_time_s FROM torrents") == [(99,)]
    await runner.once()
    assert (await store.get_torrent(ref)).risk == "none"


async def test_reading_never_writes(tmp_path: Path) -> None:
    """The page asks for the totals every half minute, whoever is looking."""
    async with await open_store(tmp_path / "tm.db", busy_timeout=0.05) as store:
        box = (await store.create_instance(Instance(name="box", base_url="http://x.test"))).id
        await store.upsert_torrents(box, [torrent(uploaded=1)])
        await store.upsert_torrents(box, [torrent(uploaded=2, ratio=3.0)])
        with closing(sqlite3.connect(store.path, isolation_level=None)) as other:
            other.execute("BEGIN IMMEDIATE")  # any write would fail
            assert (await store.stats()).uploaded == 2
            assert (await store.query_torrents(Filter(ratio_gt=2, sort="-ratio"))).total == 1
            await store.list_instances()
            await store.list_trackers()
            other.execute("ROLLBACK")


@pytest.mark.parametrize("counter", ["seeding_time", "uploaded"])
async def test_a_counter_that_goes_down_is_written_at_once(
    store: Store, box: int, counter: str
) -> None:
    """Another process would go on reading that an obligation is met."""
    column = {"seeding_time": "seeding_time_s"}.get(counter, counter)
    await store.upsert_torrents(box, [torrent(**{counter: 100})])
    await store.upsert_torrents(box, [torrent(**{counter: 200})])
    assert on_disk(store, f"SELECT {column} FROM torrents") == [(100,)]
    await store.upsert_torrents(box, [torrent(**{counter: 5})])
    assert on_disk(store, f"SELECT {column} FROM torrents") == [(5,)]


@pytest.mark.parametrize("first", [{"downloaded": 1}, {"progress": 0.001}], ids=str)
async def test_the_first_byte_is_written_at_once(
    store: Store, box: int, first: dict[str, Any]
) -> None:
    """A torrent that never got one owes nothing."""
    ((counter, value),) = first.items()
    await store.upsert_torrents(box, [torrent(state="downloading", progress=0.0)])
    await store.upsert_torrents(box, [torrent(state="downloading", **{"progress": 0.0} | first)])
    assert on_disk(store, f"SELECT {counter} FROM torrents") == [(value,)]


async def test_a_torrent_added_again_takes_its_counters_along(store: Store, box: int) -> None:
    await store.upsert_torrents(box, [torrent(added_on=1, downloaded=1000)])
    await store.upsert_torrents(box, [torrent(added_on=2, downloaded=0)])
    assert on_disk(store, "SELECT added_on, downloaded FROM torrents") == [(2, 0)]


async def test_a_failed_write_is_tried_again(
    store: Store, box: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    await store.upsert_torrents(box, [torrent("a"), torrent("b", category="old")])
    reported = [torrent("a", uploaded=9), torrent("b", category="new"), torrent("c")]
    with monkeypatch.context() as patch:
        patch.setattr("tm.store.torrents._UPSERT", "not SQL")
        with pytest.raises(sqlite3.OperationalError):
            await store.upsert_torrents(box, reported)
    rows = {t.hash: t for t in (await store.query_torrents(Filter())).items}
    assert {h: (t.uploaded, t.category) for h, t in rows.items()} == {"a": (9, ""), "b": (0, "old")}

    await store.upsert_torrents(box, reported)
    assert on_disk(store, "SELECT infohash, category FROM torrents ORDER BY 1") == [
        ("a", ""),
        ("b", "new"),
        ("c", ""),
    ]


@pytest.mark.parametrize("cancelled", [False, True], ids=["refused", "cancelled"])
async def test_until_a_write_is_done_the_last_report_counts(
    tmp_path: Path, cancelled: bool
) -> None:
    """Not the row, which is older."""
    async with await open_store(tmp_path / "tm.db", busy_timeout=0.2) as store:
        box = (await store.create_instance(Instance(name="box", base_url="http://x.test"))).id
        await store.upsert_torrents(box, [torrent(uploaded=1, category="old")])
        await store.upsert_torrents(box, [torrent(uploaded=50, category="old")])
        seen = []
        with closing(sqlite3.connect(store.path, isolation_level=None)) as other:
            other.execute("BEGIN IMMEDIATE")
            for write in (
                store.upsert_torrents(box, [torrent(uploaded=51, category="new")]),
                store.delete_torrents(box, ["a"]),
            ):
                task = asyncio.create_task(write)
                await asyncio.sleep(0.05)
                seen += (await store.query_torrents(Filter())).items
                if cancelled:
                    task.cancel()
                with pytest.raises(asyncio.CancelledError if cancelled else sqlite3.Error):
                    await task
                seen += (await store.query_torrents(Filter())).items
            other.execute("ROLLBACK")
        assert [(t.uploaded, t.category) for t in seen] == [(50, "old")] * 4
    assert on_disk(store, "SELECT uploaded, category FROM torrents") == [(50, "old")]


async def test_a_commit_that_fails_changes_nothing(
    store: Store, box: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    await store.upsert_torrents(box, [torrent(uploaded=1, category="old")])
    await store.upsert_torrents(box, [torrent(uploaded=50, category="old")])
    execute = aiosqlite.Connection.execute

    async def full(conn: aiosqlite.Connection, sql: str, *args: Any) -> Any:
        if sql == "COMMIT":
            raise sqlite3.OperationalError("database or disk is full")
        return await execute(conn, sql, *args)

    with monkeypatch.context() as patch:
        patch.setattr(aiosqlite.Connection, "execute", full)
        for write in (
            store.upsert_torrents(box, [torrent(uploaded=51, category="new")]),
            store.delete_torrents(box, ["a"]),
        ):
            with pytest.raises(sqlite3.OperationalError, match="full"):
                await write
    t = await store.get_torrent(TorrentRef(instance=box, hash="a"))
    assert (t.uploaded, t.category) == (50, "old")
    await store.upsert_torrents(box, [torrent(uploaded=51, category="new")])
    assert on_disk(store, "SELECT uploaded, category FROM torrents") == [(51, "new")]


async def test_a_write_cancelled_once_committed_is_not_undone(
    store: Store, box: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """By what was held before it."""
    await store.upsert_torrents(box, [torrent(state="downloading", progress=0.5)])
    await store.upsert_torrents(box, [torrent(state="downloading", progress=0.9)])
    done = store.upsert_torrents(box, [torrent(state="uploading", progress=1.0)])
    await cancelled_at_commit(monkeypatch, done)
    await store.persist(everything=True)
    row = "SELECT state, state_group, progress FROM torrents"
    assert on_disk(store, row) == [("uploading", "seeding", 1.0)]
    assert (await store.get_torrent(TorrentRef(instance=box, hash="a"))).state == "uploading"


async def test_after_a_change_cancelled_once_committed_a_report_is_written(
    store: Store, box: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale = "SELECT stale FROM torrents"
    for change, left in (
        (store.delete_torrents(box, ["a"]), []),
        (store.mark_instance_stale(box, True), [(1,)]),
    ):
        await store.upsert_torrents(box, [torrent()])
        await cancelled_at_commit(monkeypatch, change)
        assert on_disk(store, stale) == left
        await store.upsert_torrents(box, [torrent()])
        assert on_disk(store, stale) == [(0,)]


# ── Closing, and other processes ─────────────────────────────────────────


async def test_closing_writes_everything(tmp_path: Path) -> None:
    async with await open_store(tmp_path / "tm.db") as store:
        box = (await store.create_instance(Instance(name="box", base_url="http://x.test"))).id
        await store.upsert_torrents(box, [torrent(uploaded=1)])
        await store.upsert_torrents(box, [torrent(uploaded=2, seeding_time=3)])
    assert on_disk(store, "SELECT uploaded, seeding_time_s FROM torrents") == [(2, 3)]


async def test_closing_a_locked_database_still_closes_it(tmp_path: Path) -> None:
    store = await open_store(tmp_path / "tm.db", busy_timeout=0.05)
    box = (await store.create_instance(Instance(name="box", base_url="http://x.test"))).id
    await store.upsert_torrents(box, [torrent(uploaded=1)])
    await store.upsert_torrents(box, [torrent(uploaded=2)])
    with closing(sqlite3.connect(store.path, isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        await store.close()
        other.execute("ROLLBACK")
    assert not store._all
    assert on_disk(store, "SELECT uploaded FROM torrents") == [(1,)]


async def test_a_clock_put_back_does_not_hold_the_clocks_forever(
    clock, store: Store, box: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    await store.upsert_torrents(box, [torrent()])
    await store.upsert_torrents(box, [torrent(seeding_time=5)])
    clock.now += CLOCKS_HOLD
    monkeypatch.setattr("tm.store.base.now", lambda: disk_writes.START - 86400)
    monkeypatch.setattr("tm.store.deferred.now", lambda: disk_writes.START - 86400)
    await store.persist()
    assert on_disk(store, "SELECT seeding_time_s FROM torrents") == [(5,)]


@pytest.mark.parametrize("again", [False, True], ids=["removed", "removed and added again"])
async def test_an_instance_removed_by_another_process_takes_what_is_held_along(
    tmp_path: Path, clock, again: bool
) -> None:
    """SQLite gives the id of a removed instance to the next one added, whose
    rows must not start with someone else's."""
    async with (
        await open_store(tmp_path / "tm.db") as store,
        await open_store(tmp_path / "tm.db") as cli,
    ):
        box = (await store.create_instance(Instance(name="box", base_url="http://x.test"))).id
        await store.list_instances(totals=False)
        await store.upsert_torrents(box, [torrent(uploaded=1)])
        await store.upsert_torrents(box, [torrent(uploaded=2)])
        store._hold_trackers_read(TorrentRef(instance=box, hash="a"))

        await cli.delete_instance(box, purge_history=True)
        clock.now += 60
        if again:
            other = await cli.create_instance(Instance(name="other", base_url="http://y.test"))
            assert other.id == box
            await cli.upsert_torrents(box, [torrent(uploaded=0)])
        await store.persist(everything=True)
        assert not (store._live or store._trackers_read)
        if again:
            assert on_disk(store, "SELECT uploaded, trackers_at FROM torrents") == [(0, 0)]


async def test_a_torrent_removed_by_another_process_comes_back_if_it_is_still_there(
    tmp_path: Path, clock
) -> None:
    async with (
        await open_store(tmp_path / "tm.db") as store,
        await open_store(tmp_path / "tm.db") as cli,
    ):
        box = (await store.create_instance(Instance(name="box", base_url="http://x.test"))).id
        await store.upsert_torrents(box, [torrent("a"), torrent("b")])
        await cli.delete_torrents(box, ["a"])
        await store.persist()
        await store.upsert_torrents(box, [torrent("a", seeding_time=9), torrent("b")])
        assert await store.instance_hashes(box) == {"a", "b"}


# ── Memory ───────────────────────────────────────────────────────────────


async def test_a_locked_database_does_not_grow_the_memory(tmp_path: Path) -> None:
    async with await open_store(tmp_path / "tm.db", busy_timeout=0.01) as store:
        box = (await store.create_instance(Instance(name="box", base_url="http://x.test"))).id
        with closing(sqlite3.connect(store.path, isolation_level=None)) as other:
            other.execute("BEGIN IMMEDIATE")
            for step in range(20):
                fresh = [torrent(f"{step}-{n}") for n in range(30)]
                with pytest.raises(sqlite3.OperationalError):
                    await store.upsert_torrents(box, fresh)
                assert not store._live.get(box)
            other.execute("ROLLBACK")


async def test_what_is_held_is_one_small_entry_per_mirrored_torrent(store: Store, box: int) -> None:
    names = [f"{n:040d}" for n in range(200)]
    for step in range(20):
        await store.upsert_torrents(box, [torrent(n, uploaded=step) for n in names])
    assert len(store._live[box]) == 200
    for held in store._live[box].values():
        assert sys.getsizeof(held) + sys.getsizeof(held.written) < 300

    await store.delete_torrents(box, names[:150])
    assert set(store._live[box]) == set(names[150:])
    await store.delete_instance(box)
    assert not store._live


# ── The poller ───────────────────────────────────────────────────────────


def polling(store: Store, fake: disk_writes.FakeInstance) -> tuple[Poller, Pool, Hub]:
    pool = Pool(transport=httpx.MockTransport(fake.handle))
    hub = Hub()
    return Poller(store, hub, pool, Config().poll), pool, hub


async def listen(hub: Hub) -> AsyncIterator[str]:
    """A page open on the list. It is gone with the last reference to it."""
    page = hub.stream(Filter())
    await anext(page)
    return page


async def test_a_published_change_carries_the_counters_not_yet_written(
    clock, store: Store, box: int
) -> None:
    shape = disk_writes.Shape(clock=1.0, state=0.0, downloading=1)
    fake = disk_writes.FakeInstance(5, shape, clock)
    poller, pool, hub = polling(store, fake)
    worker = poller_module._Worker(poller, (await store.list_instances())[0])
    page = await listen(hub)
    await worker.poll()
    before = dict(on_disk(store, "SELECT infohash, seeding_time_s FROM torrents"))
    clock.now += 3
    await worker.poll()
    await page.aclose()
    seeding = [h for h, t in fake.torrents.items() if t["state"] != "downloading"]
    changes = {c.full.hash: c for c in hub._ring[-1].changes}
    now_on_disk = dict(on_disk(store, "SELECT infohash, seeding_time_s FROM torrents"))
    for h in seeding:
        assert changes[h].fields["seeding_time"] == before[h] + 3
        assert changes[h].full.seeding_time == before[h] + 3
        assert now_on_disk[h] == before[h]
    await pool.aclose()


async def test_the_poller_writes_what_is_held_every_few_minutes(
    clock, store: Store, box: int
) -> None:
    fake = disk_writes.FakeInstance(1, disk_writes.Shape(), clock)
    poller, pool, _ = polling(store, fake)
    await store.upsert_torrents(box, [torrent(uploaded=1)])
    await store.upsert_torrents(box, [torrent(uploaded=2)])
    clock.now += poller_module.PERSIST_INTERVAL - 1
    await poller._persist_due()
    assert on_disk(store, "SELECT uploaded FROM torrents") == [(1,)]
    clock.now += 1
    await poller._persist_due()
    assert on_disk(store, "SELECT uploaded FROM torrents") == [(2,)]
    await pool.aclose()


async def test_a_running_poller_writes_what_is_held(
    store: Store, box: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(poller_module, "RECONCILE_INTERVAL", 0.01)
    monkeypatch.setattr(poller_module, "PERSIST_INTERVAL", 0.0)
    await store.upsert_torrents(box, [torrent(uploaded=1)])
    await store.upsert_torrents(box, [torrent(uploaded=2)])
    await store.execute("UPDATE instances SET enabled = 0")
    persist, written = store.persist, asyncio.Event()

    async def persisted() -> None:
        await persist()
        written.set()

    monkeypatch.setattr(store, "persist", persisted)
    running = asyncio.create_task(Poller(store, Hub(), Pool(), Config().poll).run())
    async with asyncio.timeout(5):
        await written.wait()
    assert on_disk(store, "SELECT uploaded FROM torrents") == [(2,)]
    monkeypatch.undo()
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running


async def test_a_full_update_rewrites_only_what_changed(clock, store: Store, box: int) -> None:
    """The instance answers with one whenever it lost track of what it said."""
    fake = disk_writes.FakeInstance(1500, disk_writes.Shape(), clock)
    poller, pool, _ = polling(store, fake)
    worker = poller_module._Worker(poller, (await store.list_instances())[0])
    await worker.poll()

    clock.now += 60
    for fields in fake.torrents.values():
        fields["seeding_time"] += 60
    renamed, gone = fake.hashes[0], fake.hashes[1]
    fake.torrents[renamed]["name"] = "Renamed.Meanwhile"
    del fake.torrents[gone]
    worker.view.reset()
    await worker.poll()
    touched = "SELECT infohash FROM torrents WHERE updated_at = ?"
    assert on_disk(store, touched, int(clock.now)) == [(renamed,)]
    assert on_disk(store, "SELECT COUNT(*) FROM torrents") == [(1499,)]
    page = await store.query_torrents(Filter(limit=1000))
    assert all(t.seeding_time == fake.torrents[t.hash]["seeding_time"] for t in page.items)
    await pool.aclose()


# ── Attribution ──────────────────────────────────────────────────────────


async def test_the_same_announces_again_are_not_written_again(
    clock, store: Store, box: int
) -> None:
    ref = TorrentRef(instance=box, hash="a")
    announces = [
        TorrentTracker(url="https://t.hd.example/a", host="t.hd.example", status=2),
        TorrentTracker(url="** [DHT] **", host="", status=0),
    ]
    await store.upsert_torrents(box, [torrent()])
    await store.set_torrent_trackers(ref, announces)
    rows = on_disk(store, "SELECT rowid, * FROM torrent_trackers")
    first, revision = int(clock.now), store.revision

    clock.now += 600
    now = int(clock.now)
    assert await store.stale_attributions(box, now, 5) == [("a", "")]
    await store.set_torrent_trackers(ref, announces)
    assert await store.stale_attributions(box, now, 5) == []  # or it would be asked for again
    assert on_disk(store, "SELECT rowid, * FROM torrent_trackers") == rows
    assert store.revision == revision  # which moves along with any row
    await store.persist()
    assert on_disk(store, "SELECT trackers_at FROM torrents") == [(first,)]
    await store.persist(everything=True)
    assert on_disk(store, "SELECT trackers_at FROM torrents") == [(now,)]
    assert not store._trackers_read

    # A time held is never put over a later one.
    store._hold_trackers_read(ref)
    await store.execute("UPDATE torrents SET trackers_at = ?", (now + 50,))
    await store.persist(everything=True)
    assert on_disk(store, "SELECT trackers_at FROM torrents") == [(now + 50,)]

    # The same list can resolve to something else, once its host is known.
    tracker = await store.upsert_tracker(Tracker(slug="hd", name="HD"))
    await store.execute(
        "INSERT INTO tracker_hosts (host, tracker_id) VALUES ('hd.example', ?)", (tracker,)
    )
    await store.set_torrent_trackers(ref, announces)
    assert (await store.get_torrent(ref)).tracker.slug == "hd"

    announces[0].message = "unregistered torrent"
    await store.set_torrent_trackers(ref, announces)
    assert (await store.get_torrent(ref)).unregistered
    kept = on_disk(store, "SELECT rowid, url FROM torrent_trackers")
    assert kept == [row[:1] + row[3:4] for row in rows]  # in place

    replaced = TorrentTracker(url="https://other.example/a", host="other.example", status=4)
    await store.set_torrent_trackers(ref, [replaced, replaced])
    assert [t.url for t in await store.torrent_trackers(ref)] == [replaced.url]
    assert (await store.get_torrent(ref)).tracker is None
    await store.set_torrent_trackers(ref, [])
    assert await store.torrent_trackers(ref) == []

    # Gone and back within minutes: nothing is known of its announces.
    await store.set_torrent_trackers(ref, announces)
    await store.delete_torrents(box, ["a"])
    await store.upsert_torrents(box, [torrent()])
    assert await store.stale_attributions(box, now, 5) == [("a", "")]


async def test_announces_are_read_in_turn(clock, store: Store, box: int) -> None:
    """The time of a reading that is still held counts too."""
    await store.upsert_torrents(box, [torrent("a"), torrent("b"), torrent("c")])
    turns = ""
    for _ in range(9):
        clock.now += 1000
        [(infohash, _)] = await store.stale_attributions(box, int(clock.now), 1)
        await store.set_torrent_trackers(TorrentRef(instance=box, hash=infohash), [])
        turns += infohash
    assert turns == "abcabcabc"


async def test_announces_are_only_written_under_the_lock(
    store: Store, box: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resolving a host seen for the first time records it."""
    tracker = await store.upsert_tracker(Tracker(slug="hd", name="HD"))
    await store.add_tracker_host(tracker, "hd.example")
    ref = TorrentRef(instance=box, hash="a")
    announces = [TorrentTracker(url="https://t.hd.example/a", host="t.hd.example", status=2)]
    await store.upsert_torrents(box, [torrent()])
    await store.set_torrent_trackers(ref, announces)
    await store.execute("DELETE FROM tracker_hosts WHERE host = 't.hd.example'")

    seen = []
    for name in ("execute", "executemany"):
        run = getattr(aiosqlite.Connection, name)

        def watched(conn: Any, sql: str, *args: Any, run: Any = run) -> Any:
            if "INTO tracker_hosts" in sql:
                seen.append(store._write_lock.locked() and conn.in_transaction)
            return run(conn, sql, *args)

        monkeypatch.setattr(aiosqlite.Connection, name, watched)
    await store.set_torrent_trackers(ref, announces)
    assert seen == [True]
    assert on_disk(store, "SELECT COUNT(*) FROM tracker_hosts WHERE host = 't.hd.example'") == [
        (1,)
    ]


# ── A crash ──────────────────────────────────────────────────────────────

CRASH = """
    import asyncio, os, signal, sys
    from tm import secret
    from tm.models import Instance, Torrent
    from tm.store import Store

    def torrent(h, **f):
        return Torrent(hash=h, name=h, size=1000, **{"state": "uploading", **f})

    async def main():
        store = await Store.open(sys.argv[1], box=secret.Box(secret.generate_key()))
        box = (await store.create_instance(Instance(name="box", base_url="http://x.test"))).id
        await store.upsert_torrents(box, [
            torrent("seeding", uploaded=100, seeding_time=100, ratio=0.1, progress=1.0),
            torrent("finishing", state="downloading", progress=0.9),
            torrent("removed"),
        ])
        await store.persist(everything=True)
        await store.upsert_torrents(box, [
            torrent("seeding", uploaded=200, seeding_time=200, ratio=0.2, progress=1.0),
            torrent("finishing", progress=1.0, completion_on=9),
            torrent("new", uploaded=1),
        ])
        await store.delete_torrents(box, ["removed"])
        os.kill(os.getpid(), signal.SIGKILL)

    asyncio.run(main())
"""


async def test_a_killed_process_loses_only_live_columns(tmp_path: Path) -> None:
    path = str(tmp_path / "tm.db")
    script = tmp_path / "crash.py"
    script.write_text(textwrap.dedent(CRASH))
    env = os.environ | {"PYTHONPATH": str(Path(__file__).parent.parent)}
    done = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, str(script), path],
        env=env,
        capture_output=True,
        timeout=60,
    )
    assert done.returncode == -signal.SIGKILL, done.stderr.decode()

    async with await open_store(path) as store:
        assert await store.fetch_value("PRAGMA integrity_check") == "ok"
        by_hash = {t.hash: t for t in (await store.query_torrents(Filter())).items}
        assert set(by_hash) == {"seeding", "finishing", "new"}
        assert (by_hash["finishing"].state, by_hash["finishing"].progress) == ("uploading", 1.0)
        assert by_hash["finishing"].completion_on == 9
        # The last minutes of counters are gone, until the next poll.
        assert (by_hash["seeding"].uploaded, by_hash["seeding"].seeding_time) == (100, 100)
        assert by_hash["seeding"].ratio == 0.1


# ── Next to a store that writes at once ──────────────────────────────────


class EagerStore(Store):
    """Writes every row and every sample as they come: what this store did
    before it held anything."""

    async def upsert_torrents(self, instance_id: int, torrents: list[Torrent]) -> None:
        if not torrents:
            return
        columns = (
            "instance_id, infohash, infohash_v2, name, size, progress, state, state_group,"
            " dl_speed, up_speed, downloaded, uploaded, ratio, eta_s, added_on, completion_on,"
            " seeding_time_s, category, tags, save_path, first_seen_at, updated_at"
        )
        names = [c.strip() for c in columns.split(",")]
        moving = [c for c in names if c not in ("instance_id", "infohash", "first_seen_at")]
        at = int(poller_module.time.time())
        await self.execute_many(
            f"INSERT INTO torrents ({columns}) VALUES ({','.join('?' * len(names))})"
            " ON CONFLICT(instance_id, infohash) DO UPDATE SET stale=0,"
            + ",".join(f"{c}=excluded.{c}" for c in moving),
            [
                (
                    *(instance_id, t.hash, t.hash_v2, t.name, t.size, t.progress, t.state),
                    *(state_group(t.state), t.dl_speed, t.up_speed, t.downloaded, t.uploaded),
                    *(t.ratio, t.eta, t.added_on, t.completion_on, t.seeding_time, t.category),
                    *(",".join(t.tags), t.save_path, at, at),
                )
                for t in torrents
            ],
        )
        self.bump_revision()

    async def write_samples(self, instance_id: int, torrents: list[Torrent]) -> None:
        bucket = int(poller_module.time.time()) // SAMPLE_BUCKET * SAMPLE_BUCKET
        await self.execute_many(
            "INSERT OR REPLACE INTO torrent_samples VALUES (?,?,?,?,?,?,?)",
            [
                (instance_id, t.hash, bucket, t.uploaded, t.downloaded, t.ratio, t.up_speed)
                for t in torrents
            ],
        )


class Side:
    """One complete tm: a store, its poller and its API."""

    def __init__(self, store: Store, fake: disk_writes.FakeInstance) -> None:
        self.store, self.fake = store, fake
        self.poller, self.pool, self.hub = polling(store, fake)
        self.risk = RiskRunner(store, self.hub)
        self.maintenance = Maintenance(store, Config().database)
        self.worker: Any = None

    async def start(self) -> None:
        store = self.store
        await store.create_instance(Instance(name="box", base_url="http://qb.test"))
        for index in range(4):
            slug = f"tracker{index}"
            tracker = await store.upsert_tracker(Tracker(slug=slug, name=slug))
            await store.add_tracker_host(tracker, f"{slug}.example")
            await store.set_policy(
                tracker, Policy(min_ratio=1.0, min_seed_time=5 * 86400, hnr_window=9 * 86400)
            )
        for index, h in enumerate(self.fake.hashes):
            await store.save_content(
                Content(infohash=h, status=CONTENT_OK, layout_key=f"k{index // 2}", algo=1)
            )
        self.worker = poller_module._Worker(self.poller, (await store.list_instances())[0])
        cfg = Config()
        cfg.security.cookie_secure = False
        manager = tm_auth.Manager(store, cfg.security)
        await manager.set_password("admin", PASSWORD)
        deps = Deps(
            store=store,
            auth=manager,
            hub=self.hub,
            clients=self.pool,
            config=cfg,
            version="test",
            started=datetime.now(),
            actions=Dispatcher(store, self.pool, self.hub, cfg.actions, cfg.poll),
            indexer=IndexerService(store),
            content=Scanner(store, self.hub, self.pool, cfg.content, 5.0),
            upload=UploadService(store, self.pool, 5.0, "test"),
        )
        self.api = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(deps)), base_url="http://tm.test"
        )
        await self.api.post("/api/v1/auth/login", json={"username": "admin", "password": PASSWORD})

    async def answers(self) -> dict[str, Any]:
        h = self.fake.hashes
        paths = [
            *(f"torrents?sort={d}{s}&limit=15" for s in sorted(SORT_COLUMNS) for d in ("", "-")),
            "torrents?ratio_lt=1",
            "torrents?ratio_gt=1&sort=-ratio",
            "torrents?q=synthetic",
            "torrents?risk=watch",
            *(f"torrents/1/{x}" for x in h[:5]),
            *(f"torrents/1/{x}/history?range=7d" for x in h[:5]),
            *(
                "stats",
                "overview?range=24h",
                "instances",
                "trackers",
                "coverage",
                "idle?window=30d",
            ),
            *("trackers/tracker1", "trackers/tracker1/usage", "content/groups"),
            *("content/groups/k0", "library/unsorted", "library/qbit-categories"),
        ]
        out = {}
        for path in paths:
            response = await self.api.get(f"/api/v1/{path}")
            assert response.status_code == 200, (path, response.text)
            out[path] = _comparable(response.json())
        return out

    async def aclose(self) -> None:
        await self.api.aclose()
        await self.pool.aclose()


#: What differs between any two processes: the revision counter, facts about
#: the process and the size of its file, ages against the real clock.
PER_PROCESS = {
    *("revision", "uptime_seconds", "started_at", "db_size_bytes", "created_at"),
    *("activity", "stalest_success_age_seconds"),
}


def _comparable(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _comparable(v) for k, v in value.items() if k not in PER_PROCESS}
    return [_comparable(v) for v in value] if isinstance(value, list) else value


@pytest.fixture
async def sides(tmp_path: Path, clock):
    shape = disk_writes.Shape(clock=0.5, eta=0.1, speed=0.1, traffic=0.2, state=0.01)
    sides = []
    for name, cls in (("held", Store), ("eager", EagerStore)):
        box = secret.Box(secret.generate_key())
        store = await cls.open(str(tmp_path / f"{name}.db"), box=box)
        sides.append(Side(store, disk_writes.FakeInstance(40, shape, clock, seed=7)))
    for side in sides:
        await side.start()
    yield sides
    for side in sides:
        await side.aclose()
        await side.store.close()


async def test_a_day_reads_the_same_as_when_everything_was_written_at_once(
    sides: list[Side], clock
) -> None:
    held, eager = sides
    pages = [await listen(side.hub) for side in sides]
    away = held.fake.hashes[-2]
    taken: list[dict[str, Any]] = []
    back_at = 60_240  # in a bucket sampled without it

    compared = 0
    step = 120
    for elapsed in range(0, 86400 + step, step):
        clock.now = disk_writes.START + elapsed
        for side in sides:
            if elapsed == 40_080:
                # Gone from the instance, with a full resync to notice it.
                del side.fake.torrents[side.fake.hashes.pop()]
                side.worker.view.reset()
            if elapsed == 43_200:
                side.fake.hashes.remove(away)
                taken.append(side.fake.torrents.pop(away))
                side.worker.view.reset()
            if elapsed == back_at:
                side.fake.hashes.append(away)
                side.fake.torrents[away] = taken.pop(0)
                side.worker.view.reset()
            await side.worker.poll()
            await side.worker._handle_success()
            await side.poller._persist_due()
            if elapsed % 3600 == 0:
                await side.store.sync_held_releases()
                await side.risk.once()
                await side.maintenance._rollup()
            if elapsed == 4 * 3600:
                await side.maintenance._prune()
        assert [(c.fields, c.full.model_dump()) for c in (held.hub._ring[-1].changes)] == [
            (c.fields, c.full.model_dump()) for c in (eager.hub._ring[-1].changes)
        ]
        if elapsed % 14280 == 0:
            mine, theirs = await held.answers(), await eager.answers()
            for path in mine:
                assert mine[path] == theirs[path], (elapsed, path)
            compared += 1
    assert compared == 7

    # Something was indeed held all along, or this compared nothing.
    counters = "SELECT infohash, seeding_time_s FROM torrents ORDER BY infohash"
    clock.now += 3
    for side in sides:
        await side.worker.poll()
    assert on_disk(held.store, counters) != on_disk(eager.store, counters)

    for h in held.fake.hashes:
        ref = TorrentRef(instance=1, hash=h)
        # Of the time before a torrent came back, only the points stored.
        since = back_at - SAMPLE_BUCKET if h == away else 0
        history = [await side.store.samples(ref, disk_writes.START + since) for side in sides]
        assert history[0] == history[1]
        assert len(history[0]) == (86400 - since) // SAMPLE_BUCKET + (h != away)
        ago = [await side.store.recent_upload_rate(ref, 6 * 3600) for side in sides]
        assert ago[0] == ago[1]
    counted = "SELECT COUNT(*) FROM torrent_samples"
    assert on_disk(held.store, counted)[0][0] < on_disk(eager.store, counted)[0][0]

    # And once written, the two files hold the same tables.
    for side, page in zip(sides, pages, strict=True):
        await page.aclose()
        await side.store.persist(everything=True)
    for table, columns in (
        (
            "torrents",
            "infohash, uploaded, downloaded, ratio, seeding_time_s, eta_s, dl_speed, up_speed,"
            " state, state_group, progress, risk, risk_reason, tracker_id, stale",
        ),
        ("torrent_daily", "*"),
        ("torrent_trackers", "infohash, url, host, status, msg"),
        ("rollup_hourly", "*"),
        ("torrents_fts", "rowid, name"),
    ):
        sql = (
            f"SELECT {columns} FROM {table} ORDER BY 1, 2, 3"
            if columns != "rowid, name"
            else ("SELECT rowid, name FROM torrents_fts ORDER BY rowid")
        )
        assert on_disk(held.store, sql) == on_disk(eager.store, sql), table


# ── Everything at once ───────────────────────────────────────────────────


async def test_the_other_workers_write_alongside(clock, store: Store, box: int) -> None:
    fake = disk_writes.FakeInstance(60, disk_writes.Shape(clock=1.0, state=0.05), clock)
    poller, pool, _ = polling(store, fake)
    worker = poller_module._Worker(poller, (await store.list_instances())[0])
    await worker.poll()
    polling_done = asyncio.Event()

    async def poll() -> None:
        for _ in range(24):
            clock.now += 150
            await worker.poll()
        polling_done.set()

    async def repeat(work: Any) -> int:
        times = 0
        while not polling_done.is_set():
            await work()
            times += 1
        return times

    async def scan() -> None:
        found, _ = await store.next_scan_batch("", 1, 3, int(clock.now), 5)
        for c in found:
            await store.save_content(
                Content(infohash=c.hash, status=CONTENT_OK, layout_key=c.hash[:2], algo=1)
            )
        await asyncio.sleep(0)

    async def cross_seed() -> None:
        from tm.models import CrossSeedFilters

        await store.cross_seed_sources(CrossSeedFilters(), 0)

    async def read() -> None:
        await store.stats()
        by_time = (await store.query_torrents(Filter(sort="-seeding_time", limit=20))).items
        assert len(by_time) == 20
        await store.samples(TorrentRef(instance=box, hash=fake.hashes[3]), 0)

    counts = await asyncio.gather(
        poll(),
        repeat(scan),
        repeat(store.sync_held_releases),
        repeat(cross_seed),
        repeat(read),
        repeat(store.persist),
        repeat(store.write_rollups),
    )
    assert all(n for n in counts[1:])

    await store.persist(everything=True)
    rows = on_disk(store, "SELECT infohash, seeding_time_s, uploaded, state FROM torrents")
    assert len(rows) == 60
    for h, seeding_time, uploaded, state in rows:
        want = fake.torrents[h]
        assert (seeding_time, uploaded, state) == (
            want["seeding_time"],
            want["uploaded"],
            want["state"],
        )
    for h in fake.hashes:
        assert len(await store.samples(TorrentRef(instance=box, hash=h), 0)) == 13
    await pool.aclose()


# ── The bytes ────────────────────────────────────────────────────────────


async def test_an_idle_hour_writes_little(tmp_path: Path) -> None:
    """The regression this file exists for, measured in pages.

    Writing everything at once took 290 MB for this hour, and it now takes
    less than 2. The simulation is seeded: the margin is for changes elsewhere.
    """
    args = disk_writes.parse_args(["--torrents", "300", "--days", "0", "--hours", "1"])
    result = await disk_writes.simulate(args, tmp_path / "tm.db")
    by_table = result.meter.bytes_by(lambda source, page: result.names.get(page, ""))
    assert result.mb_per_hour < 4, json.dumps(by_table, indent=1)
    assert not [name for name in by_table if name.startswith("torrents_fts")]


async def test_the_measure_covers_downloads(tmp_path: Path) -> None:
    """They write at once, and by another way than what waits."""
    args = ["--torrents", "20", "--downloading", "5", "--days", "0", "--hours", "1"]
    result = await disk_writes.simulate(disk_writes.parse_args(args), tmp_path / "tm.db")
    assert result.mb_per_hour > 0
