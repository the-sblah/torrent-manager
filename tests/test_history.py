"""The five-minute history of each torrent: only the points that differ are
stored, and every reader gets all of them."""

from __future__ import annotations

import math
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from tests.test_deferred import cancelled_at_commit, on_disk, open_store, torrent
from tm.models import Instance, TorrentRef
from tm.store import Store
from tm.store.history import EVERY_TORRENT
from tm.store.history import SAMPLE_BUCKET as BUCKET
from tools.disk_writes import START, Clock


@pytest.fixture
def clock():
    clock = Clock()
    with clock.installed():
        yield clock


@pytest.fixture
async def box(store: Store) -> int:
    created = await store.create_instance(Instance(name="box", base_url="http://qb.test"))
    return created.id


async def points(store: Store, box: int, infohash: str = "a") -> list[tuple[int, int]]:
    """A torrent's history as every reader gets it, with buckets counted from
    the start of the test."""
    history = await store.samples(TorrentRef(instance=box, hash=infohash), 0)
    return [((s.bucket - START) // BUCKET, s.uploaded) for s in history]


def stored(store: Store, infohash: str = "a") -> int:
    return on_disk(store, "SELECT COUNT(*) FROM torrent_samples WHERE infohash = ?", infohash)[0][0]


async def test_only_a_point_that_differs_is_stored(clock, store: Store, box: int) -> None:
    uploads = [5, 5, 5, 7, 7, 9, 9, 9, 9, 9]
    await store.upsert_torrents(box, [torrent()])
    for bucket, uploaded in enumerate(uploads):
        clock.now = START + bucket * BUCKET + 7
        await store.write_samples(box, [torrent(uploaded=uploaded)])
    assert await points(store, box) == list(enumerate(uploads))
    assert stored(store) == 3
    assert stored(store, EVERY_TORRENT) == 10

    ref = TorrentRef(instance=box, hash="a")
    window = await store.samples(ref, START + 4 * BUCKET)
    assert [s.uploaded for s in window] == uploads[4:]
    assert await store.recent_upload_rate(ref, 3 * BUCKET + 7) == 0.0
    assert await store.recent_upload_rate(ref, 86400) == 4 / (9 * BUCKET)


async def test_any_value_of_a_point_makes_it_differ(clock, store: Store, box: int) -> None:
    values: dict[str, float] = {}
    changes = ({}, {"uploaded": 1}, {"downloaded": 1}, {"ratio": 0.5}, {"up_speed": 9})
    for count, change in enumerate(changes, 1):
        values |= change
        clock.now += BUCKET
        await store.write_samples(box, [torrent(**values)])
        assert stored(store) == count
    last = (await store.samples(TorrentRef(instance=box, hash="a"), 0))[-1]
    assert (last.uploaded, last.downloaded, last.ratio, last.up_speed) == (1, 1, 0.5, 9)


async def test_a_second_sample_in_a_bucket_replaces_the_first(
    clock, store: Store, box: int
) -> None:
    await store.upsert_torrents(box, [torrent()])
    await store.write_samples(box, [torrent(uploaded=1)])
    clock.now += BUCKET
    for uploaded in (1, 2, 3):
        await store.write_samples(box, [torrent(uploaded=uploaded)])
        assert await points(store, box) == [(0, 1), (1, uploaded)]
    await store.write_samples(box, [torrent(uploaded=1)])
    assert await points(store, box) == [(0, 1), (1, 1)]


@pytest.mark.parametrize("since", [5, 6])
async def test_after_a_clock_put_back_nothing_later_is_taken_for_the_last_point(
    clock, store: Store, box: int, since: int
) -> None:
    """The points stored before the correction are replaced one bucket at a
    time, as when every point was stored."""
    await store.upsert_torrents(box, [torrent()])

    async def sample(bucket: int, uploaded: int) -> None:
        clock.now = START + bucket * BUCKET + 1
        await store.write_samples(box, [torrent(uploaded=uploaded)])

    for bucket, uploaded in enumerate([1, 2, 3, 4, 5]):
        await sample(bucket, uploaded)
    await sample(1, since)
    assert await points(store, box) == [(0, 1), (1, since), (2, 3), (3, 4), (4, 5)]
    await sample(2, since)
    await sample(3, since)
    assert await points(store, box) == [(0, 1), (1, since), (2, since), (3, since), (4, 5)]
    await sample(5, since)  # the one in between was missed
    await sample(6, since)
    assert (await points(store, box))[-3:] == [(4, 5), (5, since), (6, since)]


async def test_a_time_when_nothing_was_sampled_stays_empty(tmp_path: Path, clock) -> None:
    """And a restart does not store again what is there."""
    for start in (0, 20):
        async with await open_store(tmp_path / "tm.db") as store:
            if start == 0:
                box = (await store.create_instance(Instance(name="b", base_url="http://x"))).id
                await store.upsert_torrents(box, [torrent("a"), torrent("b")])
            for bucket in range(start, start + 3):
                clock.now = START + bucket * BUCKET
                late = [torrent("b", uploaded=2)] if bucket >= 1 else []
                await store.write_samples(box, [torrent("a", uploaded=1), *late])
            seen = [0, 1, 2, 20, 21, 22][: start // 20 * 3 + 3]
            assert await points(store, box, "a") == [(b, 1) for b in seen]
            assert await points(store, box, "b") == [(b, 2) for b in seen[1:]]
            assert (stored(store, "a"), stored(store, "b")) == (1, 1)


@pytest.mark.parametrize("uploaded", [4, 0], ids=["as it left", "from nothing"])
@pytest.mark.parametrize("restarted", [False, True], ids=["running", "restarted"])
@pytest.mark.parametrize("back", [3, 3.5, 6, 6.5])
async def test_the_time_a_torrent_was_away_stays_empty(
    tmp_path: Path, clock, back: float, restarted: bool, uploaded: int
) -> None:
    """Whether it comes back at the poll that samples a bucket or later in it."""
    store = await open_store(tmp_path / "tm.db")
    box = (await store.create_instance(Instance(name="b", base_url="http://x"))).id
    for bucket in range(9):
        clock.now = START + bucket * BUCKET + 7
        here = [torrent("a", uploaded=4 if bucket < 3 else uploaded)]
        if bucket < 3 or bucket >= back:
            await store.upsert_torrents(box, here)
            await store.write_samples(box, [torrent("b"), *here])
        else:
            await store.write_samples(box, [torrent("b")])
        clock.now += BUCKET / 2
        if bucket == 2:
            await store.delete_torrents(box, ["a"])
            if restarted:
                await store.close()
                store = await open_store(tmp_path / "tm.db")
        elif bucket < back < bucket + 1:
            await store.upsert_torrents(box, here)
    async with store:
        # Of its first stay, only the point stored.
        again = [(bucket, uploaded) for bucket in range(math.ceil(back), 9)]
        assert await points(store, box) == [(0, 4), *again]


async def test_a_sample_cancelled_once_committed_counts(
    clock, store: Store, box: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    await store.upsert_torrents(box, [torrent()])
    await store.write_samples(box, [torrent(uploaded=1)])
    clock.now += BUCKET
    await cancelled_at_commit(monkeypatch, store.write_samples(box, [torrent(uploaded=2)]))
    clock.now += BUCKET
    await store.write_samples(box, [torrent(uploaded=1)])
    assert await points(store, box) == [(0, 1), (1, 2), (2, 1)]


async def test_a_history_with_every_point_stored_reads_as_before(
    clock, store: Store, box: int
) -> None:
    """What 0.7.1 wrote, with a gap, before the points stored since."""
    await store.upsert_torrents(box, [torrent()])
    await store.execute_many(
        "INSERT INTO torrent_samples VALUES (?, 'a', ?, ?, 0, 0.0, 0)",
        [(box, START + b * BUCKET, 4) for b in (0, 1, 2, 6, 7)],
    )
    for bucket, uploaded in ((9, 4), (10, 4), (11, 6)):
        clock.now = START + bucket * BUCKET
        await store.write_samples(box, [torrent(uploaded=uploaded)])
    assert await points(store, box) == [
        *((b, 4) for b in (0, 1, 2, 6, 7, 9, 10)),
        (11, 6),
    ]
    assert stored(store) == 6


async def test_pruning_keeps_the_point_that_still_holds(clock, store: Store, box: int) -> None:
    uploads = {"idle": [1] * 10, "late": [1] * 7 + [2] * 3, "busy": list(range(10))}
    await store.upsert_torrents(box, [torrent(h) for h in (*uploads, "gone")])
    for bucket in range(10):
        clock.now = START + bucket * BUCKET
        moved = [torrent(h, uploaded=values[bucket]) for h, values in uploads.items()]
        await store.write_samples(box, [*moved, torrent("gone")])
    await store.delete_torrents(box, ["gone"])

    await store.prune(retain_samples=4 * BUCKET, retain_rollups=10**9, retain_audit=10**9)
    for h, values in uploads.items():
        window = await store.samples(TorrentRef(instance=box, hash=h), START + 5 * BUCKET)
        assert [s.uploaded for s in window] == values[5:]
    kept = [stored(store, h) for h in (*uploads, "gone", EVERY_TORRENT)]
    assert kept == [1, 2, 5, 1, 5]

    # The last point of a torrent that left goes with the audit window.
    await store.prune(retain_samples=BUCKET, retain_rollups=10**9, retain_audit=0)
    assert [stored(store, h) for h in (*uploads, "gone")] == [1, 1, 2, 0]
    window = await store.samples(TorrentRef(instance=box, hash="late"), START + 8 * BUCKET)
    assert [s.uploaded for s in window] == [2, 2]


async def test_the_same_daily_reading_is_not_written_again(clock, store: Store, box: int) -> None:
    await store.upsert_torrents(box, [torrent(uploaded=1)])
    await store.write_rollups()
    await store.execute(
        """CREATE TRIGGER rewritten BEFORE UPDATE ON torrent_daily
           BEGIN SELECT RAISE(ABORT, 'rewritten'); END"""
    )
    clock.now += 3600
    await store.write_rollups()
    await store.upsert_torrents(box, [torrent(uploaded=2)])
    with pytest.raises(sqlite3.IntegrityError, match="rewritten"):
        await store.write_rollups()


async def test_an_instance_given_the_id_of_a_removed_one_starts_its_own(
    clock, store: Store, box: int
) -> None:
    await store.write_samples(box, [torrent(uploaded=2)])
    await store.delete_instance(box, purge_history=True)
    again = await store.create_instance(Instance(name="other", base_url="http://y.test"))
    assert again.id == box
    await store.write_samples(box, [torrent(uploaded=2)])
    assert await points(store, box) == [(0, 2)]


async def test_a_point_that_could_not_be_stored_is_not_taken_for_stored(
    clock, tmp_path: Path
) -> None:
    async with await open_store(tmp_path / "tm.db", busy_timeout=0.01) as store:
        box = (await store.create_instance(Instance(name="box", base_url="http://x.test"))).id
        with closing(sqlite3.connect(store.path, isolation_level=None)) as other:
            other.execute("BEGIN IMMEDIATE")
            for n in range(3):
                with pytest.raises(sqlite3.OperationalError):
                    await store.write_samples(box, [torrent(f"a{n}", uploaded=5)])
                assert not store._sampled
            other.execute("ROLLBACK")
        await store.write_samples(box, [torrent(uploaded=5)])
        assert await points(store, box) == [(0, 5)]


async def test_what_is_remembered_is_one_point_per_mirrored_torrent(
    clock, store: Store, box: int
) -> None:
    for step in range(20):
        clock.now += BUCKET
        await store.write_samples(box, [torrent(f"{n}", uploaded=step) for n in range(20)])
    assert len(store._sampled[box]) == 20
    await store.write_samples(box, [torrent("3", uploaded=1)])
    assert set(store._sampled[box]) == {"3"}
