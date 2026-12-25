"""The write path.

Every write is resolved against the mirror, validated, grouped per
instance, dispatched and audited. These tests care about the guards: an
unknown target must fail the whole request, a destructive action must not
happen by accident, and a partial failure must be reported as both halves.
"""

from __future__ import annotations

import pytest

from tests.fake_qbit import FakeQbit
from tm.action import (
    ConfirmationRequired,
    Dispatcher,
    Params,
    PathNotAllowed,
    Request,
    UnknownAction,
    ValidationFailed,
    allowed_path,
)
from tm.config import Config
from tm.models import Instance, Policy, TorrentRef
from tm.qbit import Pool
from tm.sse import Hub
from tm.store import Store


@pytest.fixture
def fake() -> FakeQbit:
    return FakeQbit()


@pytest.fixture
async def dispatcher(store: Store, seeded, fake: FakeQbit):
    cfg = Config()
    pool = Pool(transport=fake.transport())
    yield Dispatcher(store, pool, Hub(), cfg.actions, cfg.poll)
    await pool.aclose()


def refs(seeded, *hashes: str) -> list[TorrentRef]:
    return [TorrentRef(instance=seeded["a"].id, hash=h) for h in hashes]


# ── Validation ───────────────────────────────────────────────────────────


async def test_no_targets_is_rejected(dispatcher: Dispatcher) -> None:
    with pytest.raises(ValidationFailed, match="no targets"):
        await dispatcher.do(Request(action="start"))


async def test_unknown_action_is_rejected(dispatcher: Dispatcher, seeded) -> None:
    with pytest.raises(UnknownAction):
        await dispatcher.do(Request(action="detonate", targets=refs(seeded, "aaaa1111")))


async def test_a_target_without_an_instance_is_rejected(dispatcher: Dispatcher) -> None:
    with pytest.raises(ValidationFailed, match="instance and a hash"):
        await dispatcher.do(Request(action="start", targets=[TorrentRef(instance=0, hash="abc")]))


async def test_batch_limit_is_enforced(store: Store, seeded, fake: FakeQbit) -> None:
    cfg = Config()
    cfg.actions.max_batch = 2
    pool = Pool(transport=fake.transport())
    dispatcher = Dispatcher(store, pool, Hub(), cfg.actions, cfg.poll)
    with pytest.raises(ValidationFailed, match="exceeds the limit"):
        await dispatcher.do(
            Request(action="start", targets=refs(seeded, "aaaa1111", "bbbb2222", "cccc3333"))
        )
    await pool.aclose()


async def test_an_unknown_target_fails_the_whole_request(
    dispatcher: Dispatcher, seeded, fake: FakeQbit
) -> None:
    """Half-applying a batch is worse than refusing it: the operator cannot
    tell what happened."""
    with pytest.raises(ValidationFailed, match="not found"):
        await dispatcher.do(
            Request(action="start", targets=refs(seeded, "aaaa1111", "does-not-exist"))
        )
    assert not fake.calls_to("torrents/start")


@pytest.mark.parametrize("action", ["force_start", "set_auto_tmm"])
async def test_toggles_need_enabled(dispatcher: Dispatcher, seeded, action: str) -> None:
    with pytest.raises(ValidationFailed, match=r"params\.enabled"):
        await dispatcher.do(Request(action=action, targets=refs(seeded, "aaaa1111")))


@pytest.mark.parametrize("action", ["add_tags", "remove_tags"])
async def test_tag_actions_need_tags(dispatcher: Dispatcher, seeded, action: str) -> None:
    with pytest.raises(ValidationFailed, match=r"params\.tags"):
        await dispatcher.do(Request(action=action, targets=refs(seeded, "aaaa1111")))


async def test_a_tag_with_a_comma_is_rejected(dispatcher: Dispatcher, seeded) -> None:
    """The tags column is comma-joined, so a comma inside a tag would split
    it into two on the way back."""
    with pytest.raises(ValidationFailed, match="comma"):
        await dispatcher.do(
            Request(
                action="add_tags",
                targets=refs(seeded, "aaaa1111"),
                params=Params(tags=["a,b"]),
            )
        )


async def test_set_limits_needs_at_least_one_limit(dispatcher: Dispatcher, seeded) -> None:
    with pytest.raises(ValidationFailed, match="at least one limit"):
        await dispatcher.do(Request(action="set_limits", targets=refs(seeded, "aaaa1111")))


async def test_an_empty_category_is_legal(dispatcher: Dispatcher, seeded, fake: FakeQbit) -> None:
    """It clears the category."""
    await dispatcher.do(Request(action="set_category", targets=refs(seeded, "aaaa1111")))
    assert fake.last_form()["category"] == ""


# ── Confirmation ─────────────────────────────────────────────────────────


async def test_delete_needs_confirmation(dispatcher: Dispatcher, seeded, fake: FakeQbit) -> None:
    with pytest.raises(ConfirmationRequired):
        await dispatcher.do(Request(action="delete", targets=refs(seeded, "aaaa1111")))
    assert not fake.calls_to("torrents/delete")


async def test_delete_proceeds_once_confirmed(
    dispatcher: Dispatcher, store: Store, seeded, fake: FakeQbit
) -> None:
    result = await dispatcher.do(
        Request(action="delete", targets=refs(seeded, "aaaa1111"), params=Params(confirm=True))
    )
    assert result.outcome == "ok"
    assert fake.calls_to("torrents/delete")


async def test_a_successful_delete_clears_the_mirror_immediately(
    dispatcher: Dispatcher, store: Store, seeded
) -> None:
    """Leaving a deleted row visible invites a second attempt."""
    from tm.store import Filter, NotFoundError

    before = (await store.query_torrents(Filter())).total
    await dispatcher.do(
        Request(action="delete", targets=refs(seeded, "aaaa1111"), params=Params(confirm=True))
    )
    assert (await store.query_torrents(Filter())).total == before - 1
    with pytest.raises(NotFoundError):
        await store.get_torrent(TorrentRef(instance=seeded["a"].id, hash="aaaa1111"))


async def test_set_location_needs_confirmation(dispatcher: Dispatcher, seeded) -> None:
    """It moves data on disk."""
    with pytest.raises(ConfirmationRequired):
        await dispatcher.do(
            Request(
                action="set_location",
                targets=refs(seeded, "aaaa1111"),
                params=Params(path="/new"),
            )
        )


# ── Path guard ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("target", "prefixes", "ok"),
    [
        ("/data/films", ["/data"], True),
        ("/data", ["/data"], True),
        ("/data2/films", ["/data"], False),
        ("/data/films", ["/mnt", "/data"], True),
        ("/etc/passwd", ["/data"], False),
        ("/data/films", ["/data/"], True),
        ("/data/films", [" "], False),
    ],
)
def test_allowed_path_compares_on_boundaries(target: str, prefixes: list[str], ok: bool) -> None:
    """ "/data2" must not pass a "/data" prefix."""
    assert allowed_path(target, prefixes) is ok


async def test_a_traversal_path_is_refused(dispatcher: Dispatcher, seeded) -> None:
    with pytest.raises(PathNotAllowed):
        await dispatcher.do(
            Request(
                action="set_location",
                targets=refs(seeded, "aaaa1111"),
                params=Params(path="/data/../etc", confirm=True),
            )
        )


async def test_a_path_outside_the_allowlist_is_refused(
    store: Store, seeded, fake: FakeQbit
) -> None:
    instance = await store.get_instance(seeded["a"].id)
    instance.allowed_paths = ["/data"]
    instance.password = ""
    await store.update_instance(instance)

    cfg = Config()
    pool = Pool(transport=fake.transport())
    dispatcher = Dispatcher(store, pool, Hub(), cfg.actions, cfg.poll)
    with pytest.raises(PathNotAllowed, match="does not allow"):
        await dispatcher.do(
            Request(
                action="set_location",
                targets=refs(seeded, "aaaa1111"),
                params=Params(path="/elsewhere", confirm=True),
            )
        )
    await pool.aclose()


async def test_no_allowlist_permits_any_path(
    dispatcher: Dispatcher, seeded, fake: FakeQbit
) -> None:
    await dispatcher.do(
        Request(
            action="set_location",
            targets=refs(seeded, "aaaa1111"),
            params=Params(path="/anywhere", confirm=True),
        )
    )
    assert fake.last_form()["location"] == "/anywhere"


# ── Dispatch ─────────────────────────────────────────────────────────────


async def test_one_batched_call_per_instance(
    dispatcher: Dispatcher, seeded, fake: FakeQbit
) -> None:
    """qBittorrent takes pipe-separated hashes, so a 500-torrent action is
    one request, not 500."""
    await dispatcher.do(Request(action="recheck", targets=refs(seeded, "aaaa1111", "bbbb2222")))
    calls = fake.calls_to("torrents/recheck")
    assert len(calls) == 1
    assert fake.last_form()["hashes"] == "aaaa1111|bbbb2222"


async def test_targets_are_grouped_by_instance(
    dispatcher: Dispatcher, seeded, fake: FakeQbit
) -> None:
    await dispatcher.do(
        Request(
            action="recheck",
            targets=[
                TorrentRef(instance=seeded["a"].id, hash="aaaa1111"),
                TorrentRef(instance=seeded["b"].id, hash="dddd4444"),
            ],
        )
    )
    assert len(fake.calls_to("torrents/recheck")) == 2


async def test_an_instance_failure_is_reported_per_instance(
    store: Store, seeded, fake: FakeQbit
) -> None:
    """A partial failure is reported as both halves, because the operator
    needs to know which happened."""
    fake.login_mode = "fail"
    cfg = Config()
    pool = Pool(transport=fake.transport())
    dispatcher = Dispatcher(store, pool, Hub(), cfg.actions, cfg.poll)
    result = await dispatcher.do(Request(action="start", targets=refs(seeded, "aaaa1111")))
    assert result.outcome == "error"
    assert result.failed and result.failed[0].error
    await pool.aclose()


async def test_an_undecryptable_instance_fails_clearly(
    store: Store, seeded, fake: FakeQbit
) -> None:
    await store.execute(
        "UPDATE instances SET password_enc = ? WHERE id = ?", (b"garbage", seeded["a"].id)
    )
    cfg = Config()
    pool = Pool(transport=fake.transport())
    dispatcher = Dispatcher(store, pool, Hub(), cfg.actions, cfg.poll)
    result = await dispatcher.do(Request(action="start", targets=refs(seeded, "aaaa1111")))
    assert result.failed
    assert "decrypt" in result.failed[0].error
    await pool.aclose()


# ── Audit ────────────────────────────────────────────────────────────────


async def test_every_action_is_audited(dispatcher: Dispatcher, store: Store, seeded) -> None:
    await dispatcher.do(Request(action="recheck", targets=refs(seeded, "aaaa1111"), actor="ui"))
    entries = await store.audit()
    assert len(entries) == 1
    assert entries[0].action == "recheck"
    assert entries[0].actor == "ui"
    assert entries[0].outcome == "ok"
    assert entries[0].targets[0].hash == "aaaa1111"


async def test_a_failed_action_is_audited_too(store: Store, seeded, fake: FakeQbit) -> None:
    fake.login_mode = "fail"
    cfg = Config()
    pool = Pool(transport=fake.transport())
    dispatcher = Dispatcher(store, pool, Hub(), cfg.actions, cfg.poll)
    await dispatcher.do(Request(action="start", targets=refs(seeded, "aaaa1111")))
    entries = await store.audit()
    assert entries[0].outcome == "error"
    assert entries[0].detail
    await pool.aclose()


async def test_the_audit_summary_counts_by_action_and_outcome(
    dispatcher: Dispatcher, store: Store, seeded
) -> None:
    await dispatcher.do(Request(action="recheck", targets=refs(seeded, "aaaa1111")))
    await dispatcher.do(Request(action="reannounce", targets=refs(seeded, "aaaa1111")))
    summary = await store.audit_summary(0)
    assert summary.total == 2
    assert summary.by_action == {"recheck": 1, "reannounce": 1}
    assert summary.by_outcome == {"ok": 2}


# ── Preflight ────────────────────────────────────────────────────────────


async def test_preflight_names_the_blast_radius(
    dispatcher: Dispatcher, store: Store, seeded
) -> None:
    preflight = await dispatcher.inspect(refs(seeded, "aaaa1111", "bbbb2222"))
    assert preflight.torrents == 2
    assert preflight.size_bytes == 8_000_000_000 + 400_000_000
    assert len(preflight.instances) == 1
    assert preflight.instances[0].count == 2


async def test_preflight_skips_targets_that_are_gone(dispatcher: Dispatcher, seeded) -> None:
    """Inspecting is advisory; a vanished row should not make it fail."""
    preflight = await dispatcher.inspect(refs(seeded, "aaaa1111", "gone"))
    assert preflight.torrents == 1


async def test_preflight_reports_open_obligations(
    dispatcher: Dispatcher, store: Store, seeded
) -> None:
    """The delete guard does not block — sometimes you really do need the
    disk — but it will not let it happen by accident."""
    import time

    from tm.models import Torrent, TorrentTracker

    # The seeded rows were added long ago, so a 30-day window is already
    # breached — and a breach is not an *open* obligation. Re-add it as
    # recent so there is still something to protect.
    await store.upsert_torrents(
        seeded["a"].id,
        [
            Torrent(
                hash="bbbb2222",
                name="Some.Album.FLAC",
                size=400_000_000,
                progress=1.0,
                downloaded=400_000_000,
                state="uploading",
                ratio=0.4,
                added_on=int(time.time()) - 86400,
                category="music",
                save_path="/data/music",
            )
        ],
    )
    await store.set_torrent_trackers(
        TorrentRef(instance=seeded["a"].id, hash="bbbb2222"),
        [
            TorrentTracker(
                url="https://tracker.flac.example/x/announce",
                host="tracker.flac.example",
                status=2,
            )
        ],
    )
    await store.set_policy(seeded["flac"], Policy(min_ratio=1.0, hnr_window=30 * 86400))

    preflight = await dispatcher.inspect(refs(seeded, "bbbb2222"))
    assert len(preflight.obligations) == 1
    assert preflight.obligations[0].tracker == "Example FLAC"
    assert preflight.obligations[0].detail


# ── Cross-seed ───────────────────────────────────────────────────────────


async def test_cross_seed_needs_a_target_instance(dispatcher: Dispatcher, seeded) -> None:
    with pytest.raises(ValidationFailed, match="to_instance"):
        await dispatcher.do(Request(action="cross_seed", targets=refs(seeded, "bbbb2222")))


async def test_cross_seed_refuses_the_same_instance(
    dispatcher: Dispatcher, seeded, fake: FakeQbit
) -> None:
    result = await dispatcher.do(
        Request(
            action="cross_seed",
            targets=refs(seeded, "bbbb2222"),
            params=Params(to_instance=seeded["a"].id),
        )
    )
    assert result.failed
    assert "same" in result.failed[0].error


async def test_cross_seed_exports_from_the_source_and_adds_to_the_target(
    dispatcher: Dispatcher, seeded, fake: FakeQbit
) -> None:
    """The .torrent comes from the source instance, so the tracker is never
    asked for it again."""
    result = await dispatcher.do(
        Request(
            action="cross_seed",
            targets=refs(seeded, "bbbb2222"),
            params=Params(to_instance=seeded["b"].id),
        )
    )
    assert result.outcome == "ok"
    assert fake.calls_to("torrents/export")
    assert fake.calls_to("torrents/add")


async def test_cross_seed_carries_the_source_save_path(
    dispatcher: Dispatcher, seeded, fake: FakeQbit
) -> None:
    """Pointing the new copy at the existing data is the entire point."""
    await dispatcher.do(
        Request(
            action="cross_seed",
            targets=refs(seeded, "bbbb2222"),
            params=Params(to_instance=seeded["b"].id),
        )
    )
    body = fake.calls_to("torrents/add")[0].content
    assert b"/data/music" in body


async def test_cross_seed_to_a_missing_instance_is_a_validation_error(
    dispatcher: Dispatcher, seeded
) -> None:
    with pytest.raises(ValidationFailed):
        await dispatcher.do(
            Request(
                action="cross_seed",
                targets=refs(seeded, "bbbb2222"),
                params=Params(to_instance=9999),
            )
        )


# ── Instances fixture guard ──────────────────────────────────────────────


async def test_instance_password_survives_an_allowed_paths_edit(store: Store) -> None:
    """Regression guard for the fixture above: update_instance with an empty
    password must keep the stored one."""
    created = await store.create_instance(
        Instance(name="p", base_url="http://p.test", password="keepme")
    )
    created.password = ""
    created.allowed_paths = ["/data"]
    await store.update_instance(created)
    assert (await store.get_instance(created.id)).password == "keepme"


# ── Public trackers ──────────────────────────────────────────────────────

PRIVATE = "https://tracker.hd.example/x/announce"
PUBLIC = "udp://open.stealth.si:80/announce"


async def attach(store: Store, ref: TorrentRef, urls: list[str]) -> None:
    from tm.models import TorrentTracker
    from tm.store.hosts import host_from_announce

    await store.set_torrent_trackers(
        ref, [TorrentTracker(url=u, host=host_from_announce(u), status=2) for u in urls]
    )


async def flagged(store: Store, ref: TorrentRef) -> bool:
    return (await store.get_torrent(ref)).public_trackers


async def test_a_private_torrent_announcing_publicly_is_flagged(store: Store, seeded) -> None:
    ref = refs(seeded, "aaaa1111")[0]
    await attach(store, ref, [PRIVATE, PUBLIC])
    assert await flagged(store, ref)

    await attach(store, ref, [PRIVATE])
    assert not await flagged(store, ref)


async def test_a_torrent_of_no_known_tracker_is_not_flagged(store: Store, seeded) -> None:
    ref = refs(seeded, "aaaa1111")[0]
    await attach(store, ref, [PUBLIC])
    assert not await flagged(store, ref)


async def test_remove_public_trackers_keeps_the_private_one(
    dispatcher: Dispatcher, store: Store, seeded, fake: FakeQbit
) -> None:
    ref = refs(seeded, "aaaa1111")[0]
    await attach(store, ref, [PRIVATE, PUBLIC])
    fake.announces["aaaa1111"] = [PRIVATE, PUBLIC]

    result = await dispatcher.do(Request(action="remove_public_trackers", targets=[ref]))

    assert not result.failed
    calls = fake.calls_to("torrents/removeTrackers")
    assert len(calls) == 1
    form = fake._form(calls[0])
    assert form["hash"] == "aaaa1111"
    assert form["urls"] == PUBLIC
    assert not await flagged(store, ref)


async def test_remove_public_trackers_skips_what_has_nothing_to_remove(
    dispatcher: Dispatcher, store: Store, seeded, fake: FakeQbit
) -> None:
    ref = refs(seeded, "aaaa1111")[0]
    await attach(store, ref, [PRIVATE])
    fake.announces["aaaa1111"] = [PRIVATE]

    result = await dispatcher.do(Request(action="remove_public_trackers", targets=[ref]))

    assert not fake.calls_to("torrents/removeTrackers")
    assert result.ok[0].skipped == 1


# ── Showing it soon ──────────────────────────────────────────────────────


async def test_what_succeeded_is_polled_soon(store: Store, seeded, fake: FakeQbit) -> None:
    hurried: list[int] = []
    cfg = Config()
    pool = Pool(transport=fake.transport())
    dispatcher = Dispatcher(store, pool, Hub(), cfg.actions, cfg.poll, hurried.append)
    await dispatcher.do(Request(action="stop", targets=refs(seeded, "aaaa1111")))
    assert hurried == [seeded["a"].id]
    with pytest.raises(ValidationFailed):
        await dispatcher.do(Request(action="stop", targets=refs(seeded, "0000")))
    assert len(hurried) == 1
    await pool.aclose()
