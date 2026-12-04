"""Content groups, the scan's bookkeeping, history and upload templates."""

from __future__ import annotations

import time

import pytest

from tm.models import (
    CONTENT_OK,
    CONTENT_RETRY,
    Content,
    ContentDraft,
    Policy,
    Torrent,
    TorrentRef,
    TorrentTracker,
    UploadTemplate,
)
from tm.store import GroupFilter, NotFoundError, Store


async def identify(store: Store, infohash: str, layout: str, **kwargs: object) -> None:
    await store.save_content(
        Content(
            infohash=infohash,
            status=CONTENT_OK,
            algo=1,
            layout_key=layout,
            loose_key=kwargs.get("loose", f"loose-{layout}"),  # type: ignore[arg-type]
            piece_digest=kwargs.get("digest", ""),  # type: ignore[arg-type]
            content_size=kwargs.get("size", 1000),  # type: ignore[arg-type]
            file_count=kwargs.get("files", 2),  # type: ignore[arg-type]
            scanned_at=int(time.time()),
        )
    )


# ── Scan bookkeeping ─────────────────────────────────────────────────────


async def test_unscanned_torrents_are_candidates(store: Store, seeded) -> None:
    candidates, cursor = await store.next_scan_batch("", 1, 6, int(time.time()), 10)
    assert {c.hash for c in candidates} == {"aaaa1111", "bbbb2222", "cccc3333", "dddd4444"}
    assert cursor == "dddd4444"


async def test_a_scanned_torrent_is_not_rescanned(store: Store, seeded) -> None:
    await identify(store, "aaaa1111", "L1")
    candidates, _ = await store.next_scan_batch("", 1, 6, int(time.time()), 10)
    assert "aaaa1111" not in {c.hash for c in candidates}


async def test_a_newer_algorithm_re_arms_everything(store: Store, seeded) -> None:
    """A change in how keys are computed must trigger a re-sweep rather
    than silently mixing old keys with new ones in one group."""
    await identify(store, "aaaa1111", "L1")
    candidates, _ = await store.next_scan_batch("", 2, 6, int(time.time()), 10)
    assert "aaaa1111" in {c.hash for c in candidates}


async def test_the_cursor_walks_forward(store: Store, seeded) -> None:
    first, cursor = await store.next_scan_batch("", 1, 6, int(time.time()), 2)
    second, _ = await store.next_scan_batch(cursor, 1, 6, int(time.time()), 2)
    assert {c.hash for c in first}.isdisjoint({c.hash for c in second})


async def test_a_retry_waits_for_its_backoff(store: Store, seeded) -> None:
    """A torrent whose export keeps failing must not be retried every sweep
    forever."""
    now = int(time.time())
    await store.save_content(
        Content(
            infohash="aaaa1111",
            status=CONTENT_RETRY,
            algo=1,
            attempts=1,
            last_error="boom",
            scanned_at=now,
        )
    )
    soon, _ = await store.next_scan_batch("", 1, 6, now, 10)
    assert "aaaa1111" not in {c.hash for c in soon}

    later, _ = await store.next_scan_batch("", 1, 6, now + 7200, 10)
    assert "aaaa1111" in {c.hash for c in later}


async def test_a_retry_gives_up_after_max_attempts(store: Store, seeded) -> None:
    now = int(time.time())
    await store.save_content(
        Content(infohash="aaaa1111", status=CONTENT_RETRY, algo=1, attempts=99, scanned_at=now)
    )
    candidates, _ = await store.next_scan_batch("", 1, 6, now + 10**7, 10)
    assert "aaaa1111" not in {c.hash for c in candidates}


async def test_scan_progress_counts(store: Store, seeded) -> None:
    await identify(store, "aaaa1111", "L1")
    await identify(store, "bbbb2222", "L1")
    progress = await store.scan_progress()
    assert progress.torrents == 5
    assert progress.hashes == 4
    assert progress.scanned == 2
    assert progress.pending == 2
    assert progress.done is False


async def test_pause_survives_a_read(store: Store) -> None:
    """`tm content pause` runs in a different process from `tm serve`; the
    two share only this row."""
    await store.set_scan_paused(True)
    assert (await store.scan_state()).paused is True
    await store.set_scan_paused(False)
    assert (await store.scan_state()).paused is False


async def test_progress_is_persisted(store: Store) -> None:
    await store.save_scan_progress("cursor-1", 3, 12345, 20)
    state = await store.scan_state()
    assert state.cursor == "cursor-1"
    assert state.sweep == 3
    assert state.scanned_total == 20


async def test_rearm_puts_everything_back(store: Store, seeded) -> None:
    await identify(store, "aaaa1111", "L1")
    assert await store.rearm_content() == 1
    candidates, _ = await store.next_scan_batch("", 1, 6, int(time.time()) + 10**7, 10)
    assert "aaaa1111" in {c.hash for c in candidates}


async def test_orphan_content_is_pruned(store: Store, seeded) -> None:
    """The identity is a property of the infohash and outlives any one
    instance holding it, so there is no foreign key to do this."""
    await identify(store, "ffff0000", "L9")
    assert await store.prune_orphan_content() == 1


async def test_content_for_missing_is_not_found(store: Store) -> None:
    with pytest.raises(NotFoundError):
        await store.content_for("nope")


# ── Groups ───────────────────────────────────────────────────────────────


async def test_a_single_torrent_is_not_a_group(store: Store, seeded) -> None:
    """Content on only one torrent is not yet a group worth listing."""
    await identify(store, "bbbb2222", "L1")
    assert (await store.content_groups(GroupFilter())).total == 0


async def test_two_hashes_sharing_a_layout_make_a_group(store: Store, seeded) -> None:
    await identify(store, "bbbb2222", "L1", size=5000)
    await identify(store, "cccc3333", "L1", size=5000)
    page = await store.content_groups(GroupFilter())
    assert page.total == 1
    group = page.items[0]
    assert group.key == "L1"
    assert group.hashes == 2
    assert group.members == 2


async def test_members_and_hashes_differ_for_a_cross_seed(store: Store, seeded) -> None:
    """aaaa1111 sits on two instances: two members, one hash."""
    await identify(store, "aaaa1111", "L2")
    await identify(store, "bbbb2222", "L2")
    group = (await store.content_groups(GroupFilter())).items[0]
    assert group.members == 3  # aaaa1111 twice, bbbb2222 once
    assert group.hashes == 2


async def test_matching_digests_are_verified(store: Store, seeded) -> None:
    await identify(store, "bbbb2222", "L1", digest="D1")
    await identify(store, "cccc3333", "L1", digest="D1")
    group = (await store.content_groups(GroupFilter())).items[0]
    assert group.variants == 1
    assert group.verified is True


async def test_differing_digests_are_unverified_never_different(store: Store, seeded) -> None:
    """A different piece length hashes identical bytes differently, so a
    mismatch proves nothing."""
    await identify(store, "bbbb2222", "L1", digest="D1")
    await identify(store, "cccc3333", "L1", digest="D2")
    group = (await store.content_groups(GroupFilter())).items[0]
    assert group.variants == 2
    assert group.verified is False


async def test_group_detail_marks_variants_pairwise(store: Store, seeded) -> None:
    """A member is proven identical *to the members sharing its digest*."""
    await identify(store, "aaaa1111", "L1", digest="D1")
    await identify(store, "bbbb2222", "L1", digest="D1")
    await identify(store, "cccc3333", "L1", digest="D2")
    detail = await store.content_group("L1")
    by_hash = {m.hash: m for m in detail.torrents}
    assert by_hash["aaaa1111"].verified is True
    assert by_hash["bbbb2222"].verified is True
    assert by_hash["cccc3333"].verified is False
    assert by_hash["cccc3333"].variant != by_hash["aaaa1111"].variant


async def test_a_member_with_no_digest_is_unproven(store: Store, seeded) -> None:
    await identify(store, "bbbb2222", "L1", digest="D1")
    await identify(store, "cccc3333", "L1", digest="")
    detail = await store.content_group("L1")
    unproven = next(m for m in detail.torrents if m.hash == "cccc3333")
    assert unproven.variant == -1
    assert unproven.verified is False


async def test_related_releases_are_listed_separately(store: Store, seeded) -> None:
    """The near misses — an extra file, a resized one — are exactly what
    gets an upload rejected, so they are shown rather than hidden."""
    await identify(store, "aaaa1111", "L1", loose="SHAPE")
    await identify(store, "bbbb2222", "L1", loose="SHAPE")
    await identify(store, "cccc3333", "L2", loose="SHAPE")
    detail = await store.content_group("L1")
    assert {m.hash for m in detail.torrents} == {"aaaa1111", "bbbb2222"}
    assert {m.hash for m in detail.related} == {"cccc3333"}


async def test_a_missing_group_is_not_found(store: Store, seeded) -> None:
    with pytest.raises(NotFoundError):
        await store.content_group("nope")


async def test_groups_paginate_without_repeating(store: Store, seeded) -> None:
    for index in range(6):
        await store.upsert_torrents(
            seeded["a"].id,
            [Torrent(hash=f"h{index}a", name=f"R{index}", size=1, state="uploading")],
        )
        await store.upsert_torrents(
            seeded["b"].id,
            [Torrent(hash=f"h{index}b", name=f"R{index}", size=1, state="uploading")],
        )
        await identify(store, f"h{index}a", f"K{index}", size=1000)
        await identify(store, f"h{index}b", f"K{index}", size=1000)

    seen: list[str] = []
    cursor = ""
    for _ in range(20):
        page = await store.content_groups(GroupFilter(limit=2, cursor=cursor))
        seen += [g.key for g in page.items]
        if not page.next_cursor:
            break
        cursor = page.next_cursor
    assert len(seen) == 6
    assert len(set(seen)) == 6


async def test_group_query_filter(store: Store, seeded) -> None:
    await identify(store, "aaaa1111", "L1")
    await identify(store, "bbbb2222", "L1")
    assert (await store.content_groups(GroupFilter(query="Big"))).total == 1
    assert (await store.content_groups(GroupFilter(query="nothing"))).total == 0


async def test_a_query_matching_one_member_keeps_the_whole_group(store: Store, seeded) -> None:
    """The filter selects groups, not rows. Filtering rows would shrink the
    group below min_hashes and make a release you can plainly see vanish
    from its own search."""
    await identify(store, "aaaa1111", "L1")
    await identify(store, "bbbb2222", "L1")
    page = await store.content_groups(GroupFilter(query="Big"))
    assert page.total == 1
    assert page.items[0].hashes == 2


# ── Upload targets ───────────────────────────────────────────────────────


async def test_upload_targets_include_trackers_you_hold_or_care_about(store: Store, seeded) -> None:
    """Every tracker in the database is the wrong denominator — after a
    Prowlarr sync that is every indexer it knows about."""
    await store.upsert_tracker(
        __import__("tm.models", fromlist=["Tracker"]).Tracker(slug="unknown", name="Unknown")
    )
    await store.set_torrent_trackers(
        TorrentRef(instance=seeded["a"].id, hash="aaaa1111"),
        [TorrentTracker(url="https://tracker.hd.example/a", host="tracker.hd.example", status=2)],
    )
    await store.set_policy(seeded["flac"], Policy(min_ratio=1.0))

    targets = {t.slug for t in await store.upload_targets()}
    assert targets == {"hd", "flac"}  # held, and policy-declared
    assert "unknown" not in targets


async def test_missing_from_lists_the_trackers_without_the_content(store: Store, seeded) -> None:
    await store.set_torrent_trackers(
        TorrentRef(instance=seeded["a"].id, hash="bbbb2222"),
        [TorrentTracker(url="https://tracker.hd.example/a", host="tracker.hd.example", status=2)],
    )
    await store.set_policy(seeded["flac"], Policy(min_ratio=1.0))
    await identify(store, "bbbb2222", "L1")
    await identify(store, "cccc3333", "L1")

    group = (await store.content_groups(GroupFilter())).items[0]
    assert [t.slug for t in group.on] == ["hd"]
    assert [t.slug for t in group.missing_from] == ["flac"]


async def test_unattributed_members_make_missing_from_unreliable(store: Store, seeded) -> None:
    """While attribution is incomplete, "missing from" would be confidently
    wrong, so the group says so."""
    await identify(store, "bbbb2222", "L1")
    await identify(store, "cccc3333", "L1")
    group = (await store.content_groups(GroupFilter())).items[0]
    assert group.unattributed > 0
    assert group.attribution_pending is True


# ── History ──────────────────────────────────────────────────────────────


async def test_samples_round_trip(store: Store, seeded) -> None:
    ref = TorrentRef(instance=seeded["a"].id, hash="aaaa1111")
    await store.write_samples(seeded["a"].id, [Torrent(hash="aaaa1111", uploaded=100, ratio=0.5)])
    samples = await store.samples(ref, 0)
    assert len(samples) == 1
    assert samples[0].uploaded == 100


async def test_rewriting_a_bucket_replaces_it(store: Store, seeded) -> None:
    """A poll every 3s must cost one row per torrent per five minutes, not
    one per poll."""
    ref = TorrentRef(instance=seeded["a"].id, hash="aaaa1111")
    for uploaded in (100, 200, 300):
        await store.write_samples(seeded["a"].id, [Torrent(hash="aaaa1111", uploaded=uploaded)])
    samples = await store.samples(ref, 0)
    assert len(samples) == 1
    assert samples[0].uploaded == 300


async def test_upload_rate_needs_two_points(store: Store, seeded) -> None:
    """With no history it returns 0: assuming a torrent will make it is the
    optimistic error."""
    ref = TorrentRef(instance=seeded["a"].id, hash="aaaa1111")
    assert await store.recent_upload_rate(ref, 86400) == 0.0


async def test_upload_rate_ignores_a_counter_reset(store: Store, seeded) -> None:
    """A recheck makes the counter go down; reading that as progress would
    invent an enormous rate."""
    ref = TorrentRef(instance=seeded["a"].id, hash="aaaa1111")
    now = int(time.time())
    bucket = (now // 300) * 300
    await store.execute(
        "INSERT INTO torrent_samples (instance_id, infohash, bucket, uploaded, downloaded,"
        " ratio, up_speed) VALUES (?,?,?,?,0,0,0)",
        (seeded["a"].id, "aaaa1111", bucket - 600, 10_000),
    )
    await store.execute(
        "INSERT INTO torrent_samples (instance_id, infohash, bucket, uploaded, downloaded,"
        " ratio, up_speed) VALUES (?,?,?,?,0,0,0)",
        (seeded["a"].id, "aaaa1111", bucket, 0),
    )
    assert await store.recent_upload_rate(ref, 86400) == 0.0


async def test_rollups_fold_current_totals(store: Store, seeded) -> None:
    await store.write_rollups()
    points = await store.hourly_totals("instance", 0)
    assert len(points) == 1
    assert points[0].torrents == 5


async def test_stats(store: Store, seeded) -> None:
    stats = await store.stats()
    assert stats.torrents == 5
    assert stats.instances == 2
    assert stats.trackers == 2
    assert stats.cross_seeded == 1
    assert stats.by_group["seeding"] == 3


async def test_prune_reports_per_table(store: Store, seeded) -> None:
    removed = await store.prune(retain_samples=1, retain_rollups=1, retain_audit=1)
    assert "torrent_samples" in removed
    assert "torrent_content" in removed
    assert "sessions" in removed


# ── Upload templates and drafts ──────────────────────────────────────────


async def test_a_tracker_with_no_template_yields_a_default(store: Store, seeded) -> None:
    """Every caller wants "what are this tracker's rules", and "none set" is
    an answer."""
    template = await store.upload_template("hd")
    assert template.tracker == "hd"
    assert template.enabled is True
    assert template.set_private is True
    assert template.announce_set is False


async def test_template_round_trip(store: Store, seeded) -> None:
    await store.set_upload_template(
        UploadTemplate(
            tracker="hd",
            source_flag="HDX",
            announce_url="https://hd.example/PASSKEY/announce",
            min_description=100,
        )
    )
    stored = await store.upload_template("hd")
    assert stored.source_flag == "HDX"
    assert stored.announce_url == "https://hd.example/PASSKEY/announce"
    assert stored.announce_set is True


async def test_the_announce_url_is_encrypted_at_rest(store: Store, seeded) -> None:
    """It carries a passkey."""
    await store.set_upload_template(
        UploadTemplate(tracker="hd", announce_url="https://hd.example/PASSKEY/announce")
    )
    raw = await store.fetch_value("SELECT announce_enc FROM tracker_uploads LIMIT 1")
    assert b"PASSKEY" not in raw


async def test_a_blank_announce_keeps_the_stored_one(store: Store, seeded) -> None:
    """ "Leave blank to keep" must not silently delete a passkey."""
    await store.set_upload_template(
        UploadTemplate(tracker="hd", announce_url="https://hd.example/PASSKEY/announce")
    )
    await store.set_upload_template(UploadTemplate(tracker="hd", source_flag="HDX"))
    stored = await store.upload_template("hd")
    assert stored.announce_url == "https://hd.example/PASSKEY/announce"
    assert stored.source_flag == "HDX"


async def test_clearing_the_announce_is_explicit(store: Store, seeded) -> None:
    await store.set_upload_template(
        UploadTemplate(tracker="hd", announce_url="https://hd.example/PASSKEY/announce")
    )
    await store.clear_upload_announce("hd")
    assert (await store.upload_template("hd")).announce_url == ""


async def test_a_template_for_an_unknown_tracker_is_not_found(store: Store) -> None:
    with pytest.raises(NotFoundError):
        await store.set_upload_template(UploadTemplate(tracker="nope"))


async def test_draft_round_trip_and_deletion(store: Store) -> None:
    await store.save_content_draft(ContentDraft(layout_key="L1", mediainfo="General"))
    assert (await store.content_draft("L1")).mediainfo == "General"

    # An empty draft deletes the row rather than storing blanks.
    await store.save_content_draft(ContentDraft(layout_key="L1"))
    assert (await store.content_draft("L1")).empty is True


async def test_a_missing_draft_is_empty_not_an_error(store: Store) -> None:
    assert (await store.content_draft("never-seen")).empty is True


async def test_orphan_drafts_are_pruned(store: Store) -> None:
    await store.save_content_draft(ContentDraft(layout_key="gone", notes="x"))
    assert await store.prune_orphan_drafts() == 1


# ── Coverage ─────────────────────────────────────────────────────────────


async def test_coverage_counts_a_content_once_however_many_trackers_carry_it(
    store: Store, seeded
) -> None:
    a = seeded["a"].id
    await store.set_torrent_trackers(
        TorrentRef(instance=a, hash="bbbb2222"),
        [TorrentTracker(url="https://tracker.hd.example/a", host="tracker.hd.example", status=2)],
    )
    await store.set_torrent_trackers(
        TorrentRef(instance=a, hash="cccc3333"),
        [
            TorrentTracker(
                url="https://tracker.flac.example/a", host="tracker.flac.example", status=2
            )
        ],
    )
    await identify(store, "bbbb2222", "SHARED")
    await identify(store, "cccc3333", "SHARED")
    await identify(store, "dddd4444", "ALONE")

    cov = await store.coverage()

    assert cov.contents == 2
    by_slug = {t.slug: t for t in cov.trackers}
    assert by_slug["hd"].contents == 1
    assert by_slug["hd"].only_here == 0
    assert cov.overlap["hd"]["flac"] == 1
    assert cov.untracked == 1
    assert cov.spread == {2: 1, 0: 1}
    assert cov.unscanned >= 1


async def test_disk_bytes_counts_hardlinked_cross_seeds_once(store: Store, seeded) -> None:
    before = await store.disk_bytes()
    await identify(store, "bbbb2222", "SAME")
    await identify(store, "cccc3333", "SAME")
    after = await store.disk_bytes()
    assert after < before


async def test_single_tracker_filter_keeps_content_only_one_tracker_carries(
    store: Store, seeded
) -> None:
    from tm.store.filter import Filter

    a, b = seeded["a"].id, seeded["b"].id
    for instance, infohash, host in (
        (a, "bbbb2222", "tracker.hd.example"),
        (a, "cccc3333", "tracker.flac.example"),
        (b, "dddd4444", "tracker.hd.example"),
    ):
        await store.set_torrent_trackers(
            TorrentRef(instance=instance, hash=infohash),
            [TorrentTracker(url=f"https://{host}/a", host=host, status=2)],
        )
    await identify(store, "bbbb2222", "SHARED")
    await identify(store, "cccc3333", "SHARED")
    await identify(store, "dddd4444", "ALONE")

    page = await store.query_torrents(Filter(single_tracker=True))
    assert {t.hash for t in page.items} == {"dddd4444"}


# ── Daily readings and idle content ─────────────────────────────


async def test_write_rollups_records_todays_daily_reading(store: Store, seeded) -> None:
    await store.write_rollups()
    await store.write_rollups()
    rows = await store.fetch_all("SELECT COUNT(*), COUNT(DISTINCT day) FROM torrent_daily")
    assert rows[0][1] == 1
    assert rows[0][0] == len(await store.fetch_all("SELECT 1 FROM torrents"))


async def test_idle_content_is_measured_from_daily_readings(store: Store, seeded) -> None:
    a = seeded["a"].id
    day = (int(time.time()) // 86400) * 86400
    await store.execute("UPDATE torrents SET added_on = 0")
    for days_ago, uploaded in ((10, 0), (0, 5)):
        await store.execute(
            "INSERT INTO torrent_daily VALUES (?,?,?,?,0)",
            (a, "bbbb2222", day - days_ago * 86400, uploaded),
        )
    for days_ago, uploaded in ((10, 0), (0, 10_000_000_000)):
        await store.execute(
            "INSERT INTO torrent_daily VALUES (?,?,?,?,0)",
            (a, "aaaa1111", day - days_ago * 86400, uploaded),
        )

    # Both instances' copies of the cross-seeded movie are one content.
    await identify(store, "aaaa1111", "BIG")

    idle, measured, _ = await store.idle_contents(14 * 86400)

    names = {c.name for c in idle}
    assert "Big.Movie.2024.1080p" not in names
    assert measured >= 2
    assert any(c.uploaded == 5 for c in idle)
