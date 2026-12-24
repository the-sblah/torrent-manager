"""The incremental view and the poll cycle.

qBittorrent's sync endpoint sends *partial* updates. Holding the merged
view here is what lets the store receive complete rows and never
read-modify-write — so a bug in the merge corrupts the mirror silently,
which is why most of this file is about the merge.
"""

from __future__ import annotations

import asyncio
import math
import time
from types import SimpleNamespace

import pytest

from tests.fake_qbit import FakeQbit
from tm.config import Config
from tm.models import INSTANCE_OK, INSTANCE_UNAUTHORISED, INSTANCE_UNREACHABLE, Instance, Torrent
from tm.poller import Poller
from tm.poller.poller import changed_fields, to_model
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


def test_to_model_fills_the_state_group() -> None:
    view = View()
    view.apply(sync(full=True, torrents={"a": {"state": "uploading", "name": "A"}}))
    torrent = view.torrent("a")
    assert torrent is not None
    assert to_model(torrent).state_group == "seeding"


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


# ── Announces that never reach a tracker ─────────────────────────────────

ANNOUNCE = "https://tracker.example/abc/announce"


async def read_announces(worker, store: Store, *, minutes_later: int = 0) -> None:
    """One slow cycle, as if *minutes_later* had passed since the last one."""
    if minutes_later:
        await store.execute(
            "UPDATE torrents SET announce_failing_since = announce_failing_since - ? "
            "WHERE announce_failing_since > 0",
            (minutes_later * 60,),
        )
    worker.last_tracker = worker.last_announces = -math.inf
    await worker.poll()


async def silent(store: Store) -> list[str]:
    found = {t.hash for t in (await store.query_torrents(Filter(not_announced=True))).items}
    rows = (await store.query_torrents(Filter())).items
    # The live filter and the dashboard must agree with the query.
    assert found == {t.hash for t in rows if Filter(not_announced=True).matches(t)}
    assert (await store.stats()).not_announced == len(found)
    assert sum(k.not_announced for k in await store.list_trackers()) <= len(found)
    return sorted(found)


@pytest.fixture
def two(fake: FakeQbit) -> FakeQbit:
    fake.torrents = {
        "aaaa1111": {"infohash_v1": "aaaa1111", "name": "A", "size": 1, "state": "stalledUP"},
        "bbbb1111": {"infohash_v1": "bbbb1111", "name": "B", "size": 1, "state": "stalledUP"},
    }
    fake.statuses = {"aaaa1111": [(ANNOUNCE, 1, "")], "bbbb1111": [(ANNOUNCE, 2, "")]}
    return fake


async def test_a_torrent_no_tracker_answers_for_is_flagged_after_the_grace(
    polling: Poller, store: Store, two: FakeQbit
) -> None:
    worker = await worker_for(polling)
    await worker.poll()
    # One request for the lot, none per torrent.
    assert not two.calls_to("torrents/trackers")
    assert await silent(store) == []  # a restart contacts trackers in turn

    await read_announces(worker, store, minutes_later=29)
    assert await silent(store) == []
    await read_announces(worker, store, minutes_later=2)
    assert await silent(store) == ["aaaa1111"]

    two.statuses["aaaa1111"] = [(ANNOUNCE, 2, "")]
    await read_announces(worker, store)
    assert await silent(store) == []


async def test_the_flag_needs_a_second_reading(
    polling: Poller, store: Store, two: FakeQbit
) -> None:
    """Time alone proves nothing: tm may have been down meanwhile."""
    worker = await worker_for(polling)
    await worker.poll()
    await store.execute(
        "UPDATE torrents SET announce_failing_since = announce_failing_since - 7200, "
        "trackers_at = trackers_at - 7200 WHERE announce_failing_since > 0"
    )
    assert await silent(store) == []


async def test_one_working_announce_is_enough(polling: Poller, store: Store, two: FakeQbit) -> None:
    two.statuses["aaaa1111"] = [(ANNOUNCE, 4, "timed out"), ("https://b.example/x", 2, "")]
    worker = await worker_for(polling)
    await worker.poll()
    await read_announces(worker, store, minutes_later=60)
    assert await silent(store) == []


@pytest.mark.parametrize("state", ["stoppedUP", "queuedUP", "checkingUP", "missingFiles"])
async def test_a_torrent_not_meant_to_announce_never_counts(
    polling: Poller, store: Store, two: FakeQbit, state: str
) -> None:
    two.torrents["aaaa1111"]["state"] = state
    worker = await worker_for(polling)
    await worker.poll()
    await read_announces(worker, store, minutes_later=60)
    assert await silent(store) == []

    # Resumed, it starts from zero.
    two.torrents["aaaa1111"]["state"] = "stalledUP"
    await read_announces(worker, store)
    assert await silent(store) == []


async def test_a_torrent_with_no_tracker_never_counts(
    polling: Poller, store: Store, two: FakeQbit
) -> None:
    two.statuses["aaaa1111"] = [("** [DHT] **", 2, "")]
    worker = await worker_for(polling)
    await worker.poll()
    await read_announces(worker, store, minutes_later=60)
    assert await silent(store) == []


async def test_unregistered_and_stale_torrents_have_their_own_flag(
    polling: Poller, store: Store, two: FakeQbit
) -> None:
    two.statuses["aaaa1111"] = [(ANNOUNCE, 5, "Torrent removed by its uploader")]
    two.statuses["bbbb1111"] = [(ANNOUNCE, 4, "connection timed out")]
    worker = await worker_for(polling)
    await worker.poll()
    await read_announces(worker, store, minutes_later=60)
    assert await silent(store) == ["bbbb1111"]
    assert (await store.stats()).unregistered == 1
    await worker._handle_failure(OSError("x"))
    assert await silent(store) == []


async def test_the_count_is_kept_per_tracker(polling: Poller, store: Store, two: FakeQbit) -> None:
    from tm.models import Tracker

    await store.upsert_tracker(Tracker(slug="ex", name="Example"))
    tracker = await store.get_tracker("ex")
    await store.add_tracker_host(tracker.id, "tracker.example")
    worker = await worker_for(polling)
    await worker.poll()
    await read_announces(worker, store, minutes_later=60)
    tracker = await store.get_tracker("ex")
    assert (tracker.not_announced, tracker.torrents) == (1, 2)


async def test_only_what_changed_is_rewritten(polling: Poller, store: Store, two: FakeQbit) -> None:
    from tm.models import TorrentTracker

    worker = await worker_for(polling)
    await worker.poll()
    instance_id = (await store.list_instances())[0].id

    def announces(status: int) -> dict[str, list[TorrentTracker]]:
        return {
            h: [TorrentTracker(url=ANNOUNCE, host="tracker.example", status=s)]
            for h, s in (("aaaa1111", status), ("bbbb1111", 2), ("unknown", 2))
        }

    assert await store.set_instance_trackers(instance_id, announces(1)) == 0
    assert await store.set_instance_trackers(instance_id, announces(2)) == 1
    assert await store.set_instance_trackers(instance_id, announces(2), force=True) == 2


async def test_a_host_added_later_reattributes_unchanged_announces(
    polling: Poller, store: Store, two: FakeQbit
) -> None:
    from tm.models import Tracker

    two.statuses["bbbb1111"] = [(ANNOUNCE, 2, ""), ("https://other.example/x", 2, "")]
    await store.upsert_tracker(Tracker(slug="ex", name="Example"))
    tracker = await store.get_tracker("ex")
    await store.add_tracker_host(tracker.id, "tracker.example")
    worker = await worker_for(polling)
    await worker.poll()
    assert (await store.stats()).public_trackers == 1
    await store.add_tracker_host(tracker.id, "other.example")
    await read_announces(worker, store)
    assert (await store.stats()).public_trackers == 0


async def test_an_older_qbittorrent_is_asked_torrent_by_torrent(
    polling: Poller, store: Store, fake: FakeQbit
) -> None:
    worker = await worker_for(polling)
    await worker.poll()
    assert worker.bulk_trackers is False
    asked = len(fake.calls_to("torrents/info"))
    assert fake.calls_to("torrents/trackers")
    await read_announces(worker, store)
    assert len(fake.calls_to("torrents/info")) == asked  # not tried again
