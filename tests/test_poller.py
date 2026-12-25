"""The incremental view and the poll cycle.

qBittorrent's sync endpoint sends *partial* updates. Holding the merged
view here is what lets the store receive complete rows and never
read-modify-write — so a bug in the merge corrupts the mirror silently,
which is why most of this file is about the merge.
"""

from __future__ import annotations

import asyncio
import json
import math
import time
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from tests.fake_qbit import FakeQbit
from tm.config import Config
from tm.models import INSTANCE_OK, INSTANCE_UNAUTHORISED, INSTANCE_UNREACHABLE, Instance, Torrent
from tm.poller import Poller
from tm.poller.poller import changed_fields
from tm.qbit import MainData, Pool
from tm.qbit.view import View
from tm.sse import Hub
from tm.store import Filter, Store


def sync(
    rid: int = 1, *, full: bool = False, torrents: dict | None = None, removed: list | None = None
) -> MainData:
    return MainData(
        rid=rid, full_update=full, torrents=torrents or {}, torrents_removed=removed or []
    )


# ── The view ─────────────────────────────────────────────────────────────


def test_an_empty_view_asks_for_a_full_update() -> None:
    assert View().rid == 0


def test_a_full_update_populates_everything() -> None:
    view = View()
    changed, removed = view.apply(
        sync(full=True, torrents={"a": {"name": "A", "size": 10}, "b": {"name": "B"}})
    )
    assert set(changed) == {"a", "b"}
    assert removed == []
    assert len(view) == 2


def test_a_full_update_is_authoritative() -> None:
    """Anything absent from a full update is gone — that is what makes it
    a resync rather than a merge."""
    view = View()
    view.apply(sync(full=True, torrents={"a": {"name": "A"}, "b": {"name": "B"}}))
    _, removed = view.apply(sync(rid=2, full=True, torrents={"a": {"name": "A"}}))
    assert removed == ["b"]
    assert len(view) == 1


def test_a_partial_update_merges_rather_than_replaces() -> None:
    """The whole point: a delta carrying only `uploaded` must not wipe the
    name and size that came in the full update."""
    view = View()
    view.apply(sync(full=True, torrents={"a": {"name": "A", "size": 10, "uploaded": 0}}))
    view.apply(sync(rid=2, torrents={"a": {"uploaded": 500}}))

    torrent = view.torrent("a")
    assert torrent is not None
    assert torrent.name == "A"
    assert torrent.size == 10
    assert torrent.uploaded == 500


def test_a_delta_reports_only_what_moved() -> None:
    view = View()
    view.apply(sync(full=True, torrents={"a": {"name": "A", "uploaded": 0, "ratio": 0.0}}))
    changed, _ = view.apply(sync(rid=2, torrents={"a": {"uploaded": 500, "ratio": 0.0}}))
    # ratio was resent unchanged, so it is not part of the delta.
    assert changed == {"a": {"uploaded": 500}}


def test_a_field_tm_does_not_read_is_not_a_change() -> None:
    """qBittorrent reports some that move at every poll, for every torrent."""
    view = View()
    view.apply(sync(full=True, torrents={"a": {"name": "A", "reannounce": 60}}))
    changed, _ = view.apply(sync(rid=2, torrents={"a": {"reannounce": 57, "popularity": 1.2}}))
    assert changed == {}


def test_a_full_update_reports_what_is_empty_too() -> None:
    """It may follow a time without news, in which the upload stopped."""
    view = View()
    changed, _ = view.apply(sync(full=True, torrents={"a": {"upspeed": 0, "category": ""}}))
    assert changed == {"a": {"upspeed": 0, "category": ""}}


def test_an_unchanged_resend_produces_no_delta() -> None:
    view = View()
    view.apply(sync(full=True, torrents={"a": {"name": "A", "uploaded": 5}}))
    changed, removed = view.apply(sync(rid=2, torrents={"a": {"uploaded": 5}}))
    assert changed == {}
    assert removed == []


def test_a_newly_seen_torrent_is_reported_even_with_no_fields() -> None:
    view = View()
    changed, _ = view.apply(sync(torrents={"a": {}}))
    assert "a" in changed


def test_removals_are_reported_once() -> None:
    view = View()
    view.apply(sync(full=True, torrents={"a": {"name": "A"}}))
    _, removed = view.apply(sync(rid=2, removed=["a"]))
    assert removed == ["a"]
    # Removing it again says nothing: it is already gone.
    _, removed = view.apply(sync(rid=3, removed=["a"]))
    assert removed == []


def test_a_hybrid_torrent_is_removed_under_its_v1_hash() -> None:
    """qBittorrent keys a hybrid torrent by its truncated v2 hash; the store
    keys it by v1, so a removal must be reported under v1 to match a row."""
    view = View()
    v2 = "f" * 64
    view.apply(
        sync(
            full=True, torrents={v2[:40]: {"name": "H", "infohash_v1": "a" * 40, "infohash_v2": v2}}
        )
    )
    _, removed = view.apply(sync(rid=2, removed=[v2[:40]]))
    assert removed == ["a" * 40]


@pytest.mark.parametrize("full", [False, True])
def test_a_torrent_that_gets_a_new_id_is_not_removed(full: bool) -> None:
    """A magnet that turns out to be a hybrid torrent: qBittorrent now has it
    under its v2 hash, and tm still under its v1 hash."""
    v1, v2 = "a" * 40, "b" * 64
    view = View()
    view.apply(sync(full=True, torrents={v1: {"name": "H", "infohash_v1": v1}}))
    fields = {"name": "H", "infohash_v1": v1, "infohash_v2": v2}
    changed, removed = view.apply(
        sync(rid=2, full=full, torrents={v2[:40]: fields}, removed=[] if full else [v1])
    )
    assert list(changed) == [v2[:40]]
    assert removed == []
    assert [t.hash for t in view.all()] == [v1]


def test_reset_forces_a_full_resync() -> None:
    """After a transport failure the instance's own delta buffer may have
    moved on, so the next sync has to start over."""
    view = View()
    view.apply(sync(rid=7, full=True, torrents={"a": {"name": "A"}}))
    assert view.rid == 7
    view.reset()
    assert view.rid == 0
    assert len(view) == 0


def test_the_rid_advances() -> None:
    view = View()
    view.apply(sync(rid=42, full=True, torrents={}))
    assert view.rid == 42


def test_infohash_v1_wins_over_the_map_key() -> None:
    """qBittorrent keys by `hash`, but reports the canonical v1 infohash in
    a field; the pair (instance, infohash) is the identity."""
    view = View()
    view.apply(sync(full=True, torrents={"keyed": {"infohash_v1": "real", "name": "A"}}))
    torrent = view.torrent("keyed")
    assert torrent is not None
    assert torrent.hash == "real"


def test_total_size_is_the_fallback_for_size() -> None:
    view = View()
    view.apply(sync(full=True, torrents={"a": {"total_size": 99}}))
    torrent = view.torrent("a")
    assert torrent is not None
    assert torrent.size == 99


def test_the_fallback_for_size_outlives_the_size() -> None:
    """No file of the torrent is wanted any more."""
    view = View()
    view.apply(sync(full=True, torrents={"a": {"size": 40, "total_size": 99}}))
    view.apply(sync(rid=2, torrents={"a": {"size": 0}}))
    torrent = view.torrent("a")
    assert torrent is not None
    assert torrent.size == 99


def test_tags_are_split() -> None:
    view = View()
    view.apply(sync(full=True, torrents={"a": {"tags": "keep, hd"}}))
    torrent = view.torrent("a")
    assert torrent is not None
    assert torrent.tags == ["keep", "hd"]


def test_a_missing_torrent_is_none() -> None:
    assert View().torrent("nope") is None


# ── Field translation ────────────────────────────────────────────────────


def test_changed_fields_translates_qbit_names() -> None:
    view = View()
    view.apply(sync(full=True, torrents={"a": {"dlspeed": 100, "upspeed": 200}}))
    torrent = view.torrent("a")
    assert torrent is not None
    out = changed_fields({"dlspeed": 100, "upspeed": 200}, torrent)
    assert out["dl_speed"] == 100
    assert out["up_speed"] == 200


def test_a_state_change_carries_its_group() -> None:
    """The table filters on state_group, so a state change that did not
    carry it would leave the row in the wrong bucket until the next full
    fetch."""
    view = View()
    view.apply(sync(full=True, torrents={"a": {"state": "pausedUP"}}))
    torrent = view.torrent("a")
    assert torrent is not None
    out = changed_fields({"state": "pausedUP"}, torrent)
    assert out["state_group"] == "paused"


def test_every_delta_carries_the_hash() -> None:
    """Without it a client cannot tell which row moved."""
    view = View()
    view.apply(sync(full=True, torrents={"a": {"infohash_v1": "abc", "uploaded": 5}}))
    torrent = view.torrent("a")
    assert torrent is not None
    assert changed_fields({"uploaded": 5}, torrent)["hash"] == "abc"


def test_unknown_qbit_fields_are_dropped() -> None:
    view = View()
    view.apply(sync(full=True, torrents={"a": {"name": "A"}}))
    torrent = view.torrent("a")
    assert torrent is not None
    assert "some_new_qbit_field" not in changed_fields({"some_new_qbit_field": 1}, torrent)


# ── The poll cycle ───────────────────────────────────────────────────────


@pytest.fixture
def fake() -> FakeQbit:
    fake = FakeQbit()
    fake.torrents = {
        "aaaa1111": {
            "infohash_v1": "aaaa1111",
            "name": "Big.Movie",
            "size": 100,
            "state": "uploading",
            "uploaded": 10,
            "save_path": "/data",
        }
    }
    return fake


@pytest.fixture
async def polling(store: Store, fake: FakeQbit):
    await store.create_instance(
        Instance(name="box", base_url="http://qb.test:8080", username="u", password="p")
    )
    cfg = Config()
    pool = Pool(transport=fake.transport())
    poller = Poller(store, Hub(), pool, cfg.poll)
    yield poller
    await pool.aclose()


async def worker_for(poller: Poller):
    """Reconcile once and hand back the single worker, without its loop."""
    await poller._reconcile()
    worker, task = next(iter(poller._workers.values()))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    return worker


async def test_a_poll_mirrors_the_instance(polling: Poller, store: Store) -> None:
    worker = await worker_for(polling)
    await worker.poll()
    page = await store.query_torrents(Filter())
    assert page.total == 1
    assert page.items[0].name == "Big.Movie"
    assert page.items[0].state_group == "seeding"


async def test_a_removed_torrent_leaves_the_mirror(
    polling: Poller, store: Store, fake: FakeQbit
) -> None:
    worker = await worker_for(polling)
    await worker.poll()
    fake.torrents = {}
    fake.removed_next = ["aaaa1111"]
    await worker.poll()
    assert (await store.query_torrents(Filter())).total == 0


async def test_a_full_resync_drops_rows_the_instance_no_longer_has(
    polling: Poller, store: Store, fake: FakeQbit
) -> None:
    """A torrent removed while tm was down never appears in a removal list;
    the full resync after a restart is what notices it is gone."""
    worker = await worker_for(polling)
    await worker.poll()
    await store.upsert_torrents(worker.instance.id, [Torrent(hash="gone0000", name="Gone")])
    worker.view.reset()
    await worker.poll()
    assert {t.hash for t in (await store.query_torrents(Filter())).items} == {"aaaa1111"}


async def test_an_empty_full_resync_does_not_wipe_the_mirror(
    polling: Poller, store: Store, fake: FakeQbit
) -> None:
    worker = await worker_for(polling)
    await worker.poll()
    fake.torrents = {}
    worker.view.reset()
    await worker.poll()
    assert (await store.query_torrents(Filter())).total == 1


async def test_a_successful_poll_marks_the_instance_ok(polling: Poller, store: Store) -> None:
    worker = await worker_for(polling)
    await worker.poll()
    await worker._handle_success()
    assert (await store.list_instances())[0].state == INSTANCE_OK


async def test_a_failure_marks_rows_stale_rather_than_hiding_them(
    polling: Poller, store: Store
) -> None:
    """ "I cannot see it" and "it is gone" must not look the same."""
    worker = await worker_for(polling)
    await worker.poll()
    await worker._handle_failure(OSError("connection refused"))

    instance = (await store.list_instances())[0]
    assert instance.state == INSTANCE_UNREACHABLE
    assert all(t.stale for t in (await store.query_torrents(Filter())).items)


async def test_bad_credentials_are_distinguished_from_a_dead_network(
    polling: Poller, store: Store
) -> None:
    """Waiting will not fix a rejected password, and the operator needs to
    be told which one it is."""
    from tm.qbit import UnauthorisedError

    worker = await worker_for(polling)
    await worker._handle_failure(UnauthorisedError("nope"))
    assert (await store.list_instances())[0].state == INSTANCE_UNAUTHORISED


async def test_backoff_grows_and_is_capped(polling: Poller) -> None:
    worker = await worker_for(polling)
    waits = [await worker._handle_failure(OSError("x")) for _ in range(12)]
    assert waits[0] < waits[3]
    cap = polling.cfg.backoff_max.total_seconds()
    assert all(w <= cap * 1.25 + 0.001 for w in waits)


async def test_recovery_clears_the_stale_flag_and_the_backoff(
    polling: Poller, store: Store
) -> None:
    worker = await worker_for(polling)
    await worker.poll()
    await worker._handle_failure(OSError("x"))
    assert worker.backoff > 0

    await worker.poll()
    await worker._handle_success()
    assert worker.backoff == 0
    assert worker.failures == 0
    assert not any(t.stale for t in (await store.query_torrents(Filter())).items)


async def test_a_failure_forces_the_next_sync_to_be_full(polling: Poller) -> None:
    worker = await worker_for(polling)
    await worker.poll()
    assert worker.view.rid != 0
    await worker._handle_failure(OSError("x"))
    assert worker.view.rid == 0


async def test_attribution_is_refreshed_on_the_slow_cadence(
    polling: Poller, store: Store, fake: FakeQbit
) -> None:
    worker = await worker_for(polling)
    await worker.poll()  # first poll also refreshes: it never has yet
    assert fake.calls_to("torrents/trackers")

    from tm.models import TorrentRef

    instance_id = (await store.list_instances())[0].id
    announces = await store.torrent_trackers(TorrentRef(instance=instance_id, hash="aaaa1111"))
    assert [a.host for a in announces] == ["tracker.example"]


async def test_samples_are_written(polling: Poller, store: Store) -> None:
    from tm.models import TorrentRef

    worker = await worker_for(polling)
    await worker.poll()
    instance_id = (await store.list_instances())[0].id
    samples = await store.samples(TorrentRef(instance=instance_id, hash="aaaa1111"), 0)
    assert len(samples) == 1
    assert samples[0].uploaded == 10


async def test_the_first_poll_samples_and_attributes_just_after_boot(
    polling: Poller, store: Store, fake: FakeQbit, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The monotonic clock counts from boot: a fresh CI runner or a host
    # rebooted a minute ago reads less than either interval.
    from tm.models import TorrentRef

    # The poller's clock alone: asyncio's own must keep running.
    fake_time = SimpleNamespace(
        monotonic=lambda: 42.0, time=time.time, perf_counter=time.perf_counter
    )
    monkeypatch.setattr("tm.poller.poller.time", fake_time)
    worker = await worker_for(polling)
    await worker.poll()
    assert fake.calls_to("torrents/trackers")
    instance_id = (await store.list_instances())[0].id
    assert await store.samples(TorrentRef(instance=instance_id, hash="aaaa1111"), 0)


@pytest.mark.parametrize("interval", [3.05, 240])  # polls take time too
async def test_every_history_bucket_gets_a_sample(
    polling: Poller, store: Store, monkeypatch: pytest.MonkeyPatch, interval: float
) -> None:
    from tm.models import TorrentRef

    clock = SimpleNamespace(now=1_767_571_200.0 + 290)
    fake_time = SimpleNamespace(
        monotonic=lambda: clock.now, time=lambda: clock.now, perf_counter=time.perf_counter
    )
    monkeypatch.setattr("tm.poller.poller.time", fake_time)
    monkeypatch.setattr("tm.store.base.time", fake_time)
    worker = await worker_for(polling)
    polled = []
    for _ in range(int(3600 / interval)):
        polled.append(int(clock.now))
        await worker.poll()
        clock.now += interval
    instance_id = (await store.list_instances())[0].id
    samples = await store.samples(TorrentRef(instance=instance_id, hash="aaaa1111"), 0)
    assert [s.bucket for s in samples] == sorted({at // 300 * 300 for at in polled})


# ── Reconciliation ───────────────────────────────────────────────────────


async def test_a_disabled_instance_is_not_polled(store: Store, fake: FakeQbit) -> None:
    created = await store.create_instance(
        Instance(name="off", base_url="http://x.test", enabled=False)
    )
    assert created.enabled is False
    pool = Pool(transport=fake.transport())
    poller = Poller(store, Hub(), pool, Config().poll)
    await poller._reconcile()
    assert poller._workers == {}
    await poller._stop_all()
    await pool.aclose()


async def test_an_undecryptable_instance_is_not_polled(store: Store, fake: FakeQbit) -> None:
    """Retrying it every few seconds would only fill the log with the same
    failure; it stays listed and editable instead."""
    created = await store.create_instance(
        Instance(name="broken", base_url="http://x.test", password="p")
    )
    await store.execute(
        "UPDATE instances SET password_enc = ? WHERE id = ?", (b"garbage", created.id)
    )
    pool = Pool(transport=fake.transport())
    poller = Poller(store, Hub(), pool, Config().poll)
    await poller._reconcile()
    assert poller._workers == {}
    await poller._stop_all()
    await pool.aclose()


async def test_a_deleted_instance_stops_its_worker(polling: Poller, store: Store) -> None:
    await polling._reconcile()
    assert len(polling._workers) == 1
    instance_id = (await store.list_instances())[0].id
    await store.delete_instance(instance_id)
    await polling._reconcile()
    assert polling._workers == {}
    await polling._stop_all()


async def test_reconcile_is_idempotent(polling: Poller) -> None:
    await polling._reconcile()
    first = next(iter(polling._workers.values()))[0]
    await polling._reconcile()
    assert next(iter(polling._workers.values()))[0] is first
    await polling._stop_all()


async def test_attribution_reaches_hybrid_torrents_and_survives_a_404(
    polling: Poller, store: Store, fake: FakeQbit
) -> None:
    from tm.models import TorrentRef

    v2 = "bbbb2222" * 8
    # qBittorrent keys a hybrid torrent by its truncated v2 infohash.
    fake.torrents = {
        v2[:40]: {
            "infohash_v1": "bbbb1111",
            "infohash_v2": v2,
            "name": "Hybrid",
            "size": 1,
            "state": "uploading",
        },
        "cccc1111": {"infohash_v1": "cccc1111", "name": "Plain", "size": 1, "state": "uploading"},
    }
    worker = await worker_for(polling)
    await worker.poll()
    instance_id = (await store.list_instances())[0].id
    for torrent_hash in ("bbbb1111", "cccc1111"):
        announces = await store.torrent_trackers(
            TorrentRef(instance=instance_id, hash=torrent_hash)
        )
        assert [a.host for a in announces] == ["tracker.example"], torrent_hash

    # A torrent qBittorrent no longer answers for does not stop the others.
    del fake.torrents["cccc1111"]
    fake.torrents["dddd1111"] = {"infohash_v1": "dddd1111", "name": "New", "size": 1}
    await store.execute("UPDATE torrents SET trackers_at = 0")
    worker.last_tracker = -math.inf
    await worker.poll()
    announces = await store.torrent_trackers(TorrentRef(instance=instance_id, hash="dddd1111"))
    assert [a.host for a in announces] == ["tracker.example"]


async def test_a_published_change_says_which_row_moved(polling: Poller, fake: FakeQbit) -> None:
    """The page looks its rows up by instance and hash. Without the instance
    it found none, and no live change ever reached the table."""
    worker = await worker_for(polling)
    page = polling.hub.stream(Filter())
    await anext(page)
    await worker.poll()
    [row] = json.loads((await anext(page)).split("data: ", 1)[1])["changed"]
    assert (row["instance"], row["hash"], row["name"]) == (
        worker.instance.id,
        "aaaa1111",
        "Big.Movie",
    )
    await page.aclose()


async def test_the_status_is_written_only_when_it_changes(
    polling: Poller, fake: FakeQbit, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = await worker_for(polling)
    written: list[str] = []
    write = polling.store.set_instance_status

    async def noted(instance_id: int, state: str, *rest: str) -> None:
        written.append(state)
        await write(instance_id, state, *rest)

    monkeypatch.setattr(polling.store, "set_instance_status", noted)
    await worker._handle_success()
    worker.update(await polling.store.get_instance(worker.instance.id))
    for _ in range(3):
        await worker._handle_success()
    assert written == ["ok"]

    # Back up before the worker was told that the instance had been down.
    await worker._handle_failure(RuntimeError("down"))
    await worker._handle_success()
    assert written == ["ok", "unreachable", "ok"]
    assert (await polling.store.get_instance(worker.instance.id)).state == "ok"


async def test_nothing_is_read_back_for_nobody(
    polling: Poller, fake: FakeQbit, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Most polls happen with no page open. One opened since, or that comes
    back after a while, is not left with what it had."""
    worker = await worker_for(polling)
    monkeypatch.setattr("tm.sse.LINGER", 0.0)

    async def read_back(*_: object) -> list[Torrent]:
        raise AssertionError("for whom?")

    with monkeypatch.context() as patch:
        patch.setattr(polling.store, "torrents_by_hashes", read_back)
        seen = polling.store.revision
        await worker.poll()
    back = polling.hub.stream(Filter(), seen)
    async with asyncio.timeout(2):
        await anext(back)
        assert "event: resync" in await anext(back)
        fake.torrents["aaaa1111"]["uploaded"] = 99
        worker.view.reset()
        await worker.poll()
        assert '"uploaded":99' in await anext(back)
    await back.aclose()


# ── How often ────────────────────────────────────────────────────────────


async def polls(poller: Poller, seconds: float) -> int:
    """How many polls the running worker makes in this much real time."""
    worker = next(iter(poller._workers.values()))[0]
    count = 0
    real = worker.poll

    async def counted() -> None:
        nonlocal count
        count += 1
        await real()

    worker.poll = counted  # type: ignore[method-assign]
    await asyncio.sleep(seconds)
    worker.poll = real  # type: ignore[method-assign]
    return count


@pytest.fixture
async def running(polling: Poller, store: Store):
    """A worker in its loop, asleep for an hour after a first poll."""
    [instance] = await store.list_instances()
    await store.update_instance(instance.model_copy(update={"poll_interval": 3600}))
    stream = polling.hub.stream(Filter())
    await anext(stream)
    task = asyncio.create_task(polling.run())
    async with asyncio.timeout(5):
        async for frame in stream:
            if frame.startswith("event: torrents"):
                break
    await stream.aclose()
    yield polling
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_a_long_interval_is_kept(running: Poller) -> None:
    assert await polls(running, 0.2) == 0


async def test_an_action_has_its_instance_polled_at_once_and_then_often(
    running: Poller, monkeypatch: pytest.MonkeyPatch
) -> None:
    """qBittorrent may not show the change on the first poll."""
    monkeypatch.setattr("tm.poller.poller.HURRY_INTERVAL", 0.02)
    monkeypatch.setattr("tm.poller.poller.HURRY_FOR", 0.1)
    running.hurry(1)
    assert 2 <= await polls(running, 0.3) <= 7
    assert await polls(running, 0.2) == 0
    running.hurry(99)  # an instance nobody polls


async def test_many_actions_do_not_make_as_many_polls(
    running: Poller, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tm.poller.poller.HURRY_INTERVAL", 0.1)
    counted = asyncio.create_task(polls(running, 0.35))
    for _ in range(50):
        await asyncio.sleep(0.005)
        running.hurry(1)
    assert 2 <= await counted <= 5


@pytest.mark.parametrize(
    "change",
    [
        {"poll_interval": 7200},
        {"base_url": "http://qb.test:8080/qb"},
        {"username": "other"},
        {"password": "other"},
        {"tls_skip_verify": True},
    ],
    ids=lambda change: next(iter(change)),
)
async def test_new_settings_do_not_wait_for_the_next_poll(
    running: Poller, change: dict[str, Any]
) -> None:
    worker = next(iter(running._workers.values()))[0]
    worker.update(worker.instance.model_copy(update=change))
    assert await polls(running, 0.2) == 1
    worker.update(worker.instance.model_copy(update={"last_error": "read again"}))
    assert await polls(running, 0.2) == 0


@pytest.mark.parametrize("cause", ["action", "correction"])
async def test_what_ends_the_wait_after_a_failure(
    running: Poller, fake: FakeQbit, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    """It grows for an instance that keeps failing, not for one that somebody
    has just seen to."""
    for limit in ("backoff_min", "backoff_max"):
        monkeypatch.setattr(running.cfg, limit, timedelta(hours=1))
    worker = next(iter(running._workers.values()))[0]
    fake.login_mode, fake.expire_next = "fail", 1
    worker.update(worker.instance.model_copy(update={"poll_interval": 7200}))
    assert await polls(running, 0.2) == 1
    assert worker.failures == 1

    fake.login_mode = "ok"
    if cause == "action":
        running.hurry(worker.instance.id)
    else:
        worker.update(worker.instance.model_copy(update={"password": "right"}))
    assert await polls(running, 0.2) == 1
    assert worker.failures == 0


async def test_hurrying_never_slows_an_instance_down(
    running: Poller, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tm.poller.poller.HURRY_INTERVAL", 60)
    worker = next(iter(running._workers.values()))[0]
    worker.instance = worker.instance.model_copy(update={"poll_interval": 1})
    running.hurry(worker.instance.id)
    assert await polls(running, 1.3) == 2


async def test_an_instance_replaced_under_the_same_id_starts_over(
    running: Poller, store: Store, clock_apart: None
) -> None:
    """Removed and added again between two looks: SQLite reuses the id, and
    the view held is of the other one."""
    before = next(iter(running._workers.values()))[0]
    await store.delete_instance(before.instance.id)
    again = await store.create_instance(Instance(name="other", base_url="http://qb.test:8080"))
    assert again.id == before.instance.id
    await store.list_instances()  # a page, before the old worker's last word
    await store.write_samples(again.id, [Torrent(instance=again.id, hash="old")])
    await running._reconcile()
    assert next(iter(running._workers.values()))[0] is not before
    assert "old" not in store._sampled.get(again.id, {})


@pytest.fixture
def clock_apart(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rows created by the test are a minute younger than the fixture's."""
    monkeypatch.setattr("tm.store.instances.now", lambda: int(time.time()) + 60)
