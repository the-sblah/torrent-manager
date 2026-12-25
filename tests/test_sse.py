"""The SSE hub."""

from __future__ import annotations

import asyncio
import json

import pytest

from tm.models import Torrent, TorrentRef
from tm.sse import (
    EVENT_RESYNC,
    EVENT_SHUTDOWN,
    RECONNECT_MS,
    Change,
    Hub,
    frame,
    parse_last_event_id,
)
from tm.store import Filter


def change(instance: int, torrent_hash: str, **fields: object) -> Change:
    full = Torrent(instance=instance, hash=torrent_hash, name=fields.get("name", "X"))  # type: ignore[arg-type]
    for key, value in fields.items():
        setattr(full, key, value)
    return Change(fields={"instance": instance, "hash": torrent_hash, **fields}, full=full)


async def first(gen, deadline: float = 2.0) -> str:  # type: ignore[no-untyped-def]
    """Read one frame, bounded: an endless stream should fail, not hang."""
    return await asyncio.wait_for(gen.__anext__(), deadline)


def payload(text: str) -> dict:
    return json.loads(text.split("data: ", 1)[1])


# ── Framing ──────────────────────────────────────────────────────────────


def test_frame_shape() -> None:
    assert frame("torrents", 42, {"a": 1}) == 'event: torrents\nid: 42\ndata: {"a":1}\n\n'


def test_frame_omits_a_zero_id() -> None:
    assert "id:" not in frame("resync", 0, {})


@pytest.mark.parametrize(("raw", "value"), [("42", 42), (" 42 ", 42), ("", 0), ("x", 0)])
def test_parse_last_event_id(raw: str, value: int) -> None:
    assert parse_last_event_id(raw) == value


# ── Subscribing ──────────────────────────────────────────────────────────


async def test_client_is_hashable() -> None:
    """A dataclass generates __eq__, which sets __hash__ to None. The hub
    keeps clients in a set, so without eq=False the first subscriber raises
    *after* the 200 has gone out and the stream silently yields nothing."""
    hub = Hub(coalesce=0.01)
    gen = hub.stream(Filter(), 0)
    assert (await first(gen)).endswith(": connected\n\n")
    assert hub.client_count == 1
    await gen.aclose()


async def test_connects_immediately() -> None:
    """A comment frame up front so proxies flush headers and the browser
    fires onopen rather than waiting for the first change."""
    hub = Hub(coalesce=0.01)
    gen = hub.stream(Filter(), 0)
    assert "\n: connected\n" in await first(gen)
    await gen.aclose()


async def test_delta_reaches_a_matching_client() -> None:
    hub = Hub(coalesce=0.01)
    gen = hub.stream(Filter(), 0)
    await first(gen)
    hub.publish_delta(5, [change(1, "abc", ratio=1.5)], [])
    assert payload(await first(gen))["changed"] == [{"instance": 1, "hash": "abc", "ratio": 1.5}]
    await gen.aclose()


async def test_filter_excludes_a_non_matching_change() -> None:
    """The hub evaluates each client's filter locally rather than going back
    to the database per subscriber per delta."""
    hub = Hub(coalesce=0.01)
    gen = hub.stream(Filter(categories=["films"]), 0)
    await first(gen)
    hub.publish_delta(5, [change(1, "abc", category="music")], [])
    hub.publish("instance", 6, {"id": 1})
    # The instance event arrives; the filtered-out torrent change does not.
    assert "event: instance" in await first(gen)
    await gen.aclose()


async def test_changes_coalesce_per_torrent() -> None:
    """A burst on a busy instance must not become a burst of frames."""
    hub = Hub(coalesce=0.05)
    gen = hub.stream(Filter(), 0)
    await first(gen)
    hub.publish_delta(1, [change(1, "abc", ratio=1.0)], [])
    hub.publish_delta(2, [change(1, "abc", ratio=2.0)], [])
    hub.publish_delta(3, [change(1, "abc", ratio=3.0)], [])
    changed = payload(await first(gen))["changed"]
    assert len(changed) == 1
    assert changed[0]["ratio"] == 3.0
    await gen.aclose()


async def test_a_removal_supersedes_a_pending_change() -> None:
    """Telling a client a torrent changed *and* was removed in one frame
    would leave it guessing which happened last."""
    hub = Hub(coalesce=0.05)
    gen = hub.stream(Filter(), 0)
    await first(gen)
    hub.publish_delta(1, [change(1, "abc", ratio=1.0)], [])
    hub.publish_delta(2, [], [TorrentRef(instance=1, hash="abc")])
    body = payload(await first(gen))
    assert body.get("removed") == [{"instance": 1, "hash": "abc"}]
    assert "changed" not in body
    await gen.aclose()


async def test_empty_delta_is_not_published() -> None:
    hub = Hub(coalesce=0.01)
    hub.publish_delta(1, [], [])
    assert len(hub._ring) == 0


async def test_non_torrent_events_are_unfiltered() -> None:
    """Instance status and scan progress are not per-torrent, so no filter
    applies to them."""
    hub = Hub(coalesce=0.01)
    gen = hub.stream(Filter(categories=["nothing-matches"]), 0)
    await first(gen)
    hub.publish("content", 9, {"scanned": 5})
    assert "event: content" in await first(gen)
    await gen.aclose()


async def test_client_is_removed_on_disconnect() -> None:
    hub = Hub(coalesce=0.01)
    gen = hub.stream(Filter(), 0)
    await first(gen)
    assert hub.client_count == 1
    await gen.aclose()
    assert hub.client_count == 0


# ── Last-Event-ID ────────────────────────────────────────────────────────


async def test_replays_what_was_missed() -> None:
    hub = Hub(coalesce=0.05)
    hub.publish_delta(10, [change(1, "abc", ratio=1.0)], [])
    hub.publish_delta(11, [change(1, "def", ratio=2.0)], [])
    gen = hub.stream(Filter(), 10)
    await first(gen)
    changed = payload(await first(gen))["changed"]
    assert [c["hash"] for c in changed] == ["def"]
    await gen.aclose()


async def test_a_gap_yields_a_resync_not_a_silent_hole() -> None:
    """A client that cannot be caught up must refetch and be correct,
    rather than quietly showing stale rows forever."""
    hub = Hub(coalesce=0.01, backlog=2)
    for revision in range(100, 105):
        hub.publish_delta(revision, [change(1, f"h{revision}")], [])
    gen = hub.stream(Filter(), 50)
    await first(gen)
    assert EVENT_RESYNC in await first(gen)
    await gen.aclose()


async def test_an_id_from_before_a_restart_yields_a_resync() -> None:
    """The revision counter is seeded from the wall clock precisely so a
    reconnect from a previous process is detectable. Trusting it is how a
    browser left open across a restart shows stale rows forever."""
    hub = Hub(coalesce=0.01, start_revision=1000)
    gen = hub.stream(Filter(), 999)
    await first(gen)
    assert EVENT_RESYNC in await first(gen)
    await gen.aclose()


async def test_a_current_id_on_an_idle_hub_does_not_resync() -> None:
    """An unnecessary resync on every reconnect would make an idle server
    refetch constantly."""
    hub = Hub(coalesce=0.05, start_revision=1000)
    gen = hub.stream(Filter(), 1500)
    assert (await first(gen)).endswith(": connected\n\n")
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(gen.__anext__(), 0.2)
    await gen.aclose()


async def test_a_client_that_left_is_listened_for_a_while(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub = Hub()
    assert not hub.listening
    gen = hub.stream(Filter())
    await first(gen)
    assert hub.listening
    await gen.aclose()
    assert hub.listening  # its connection may just have dropped
    monkeypatch.setattr("tm.sse.LINGER", 0.0)
    assert not hub.listening


async def test_a_skipped_delta_is_a_gap_for_whoever_was_there_before() -> None:
    hub = Hub(coalesce=0.05, start_revision=1000)
    hub.publish_delta(1001, [change(1, "a")], [])
    hub.skip_delta(1002)
    assert not hub._ring  # of no use to anybody now
    gen = hub.stream(Filter(), 1001)
    await first(gen)
    assert EVENT_RESYNC in await first(gen)
    await gen.aclose()

    # Whoever fetched the list since is up to date.
    gen = hub.stream(Filter(), 1002)
    await first(gen)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(gen.__anext__(), 0.2)
    await gen.aclose()


# ── Backpressure ─────────────────────────────────────────────────────────


async def test_a_hopeless_client_is_dropped_not_waited_on() -> None:
    """Stalling the poller behind one slow browser would be worse for
    everyone than dropping it; it reconnects with Last-Event-ID."""
    hub = Hub(coalesce=10.0)
    gen = hub.stream(Filter(), 0)
    await first(gen)
    for i in range(500):
        hub.publish("instance", i, {"n": i})
    assert hub.client_count == 0 or any(c.closed for c in hub._clients)
    await gen.aclose()


# ── Shutting down ────────────────────────────────────────────────────────


async def test_the_first_frame_sets_the_reconnect_delay() -> None:
    """Should the process die without announcing it, the browser's own
    reconnects wait RECONNECT_MS rather than its default few seconds."""
    hub = Hub()
    gen = hub.stream(Filter())
    assert (await first(gen)).startswith(f"retry: {RECONNECT_MS}\n")
    await gen.aclose()


async def test_a_shutdown_is_announced_and_ends_the_stream() -> None:
    """uvicorn waits for open connections before the application's own
    shutdown runs, and a stream never ends by itself: each open tab used
    to hold the process for the whole grace period."""
    hub = Hub()
    gen = hub.stream(Filter())
    await first(gen)
    assert hub.shutdown() == 1

    text = await first(gen)
    assert text.startswith(f"event: {EVENT_SHUTDOWN}\n")
    assert payload(text) == {"retry_ms": RECONNECT_MS}
    with pytest.raises(StopAsyncIteration):
        await first(gen)
    assert hub.client_count == 0


async def test_a_stream_opened_during_shutdown_is_told_at_once() -> None:
    hub = Hub()
    hub.shutdown()
    frames = [text async for text in hub.stream(Filter())]
    assert len(frames) == 1 and frames[0].startswith(f"event: {EVENT_SHUTDOWN}\n")
    assert hub.client_count == 0


# ── Memory ───────────────────────────────────────────────────────────────


async def test_the_backlog_is_bounded_by_what_it_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    """The longer the poll interval, the larger each delta: a number of
    deltas alone bounds nothing."""
    monkeypatch.setattr("tm.sse.MAX_BUFFERED_CHANGES", 10)
    hub = Hub(coalesce=0.05)
    for revision in range(100, 110):
        hub.publish_delta(revision, [change(1, f"{revision}-{n}") for n in range(4)], [])
        assert sum(len(d.changes) for d in hub._ring) == hub._buffered <= 10
    assert [d.revision for d in hub._ring] == [108, 109]

    # What is still held is replayed, and what is gone is owned up to.
    recent, old = hub.stream(Filter(), 107), hub.stream(Filter(), 105)
    await first(recent)
    assert len(payload(await first(recent))["changed"]) == 8
    await first(old)
    assert EVENT_RESYNC in await first(old)
    await recent.aclose()
    await old.aclose()


async def test_one_huge_delta_is_kept_so_a_missed_one_is_noticed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("tm.sse.MAX_BUFFERED_CHANGES", 10)
    hub = Hub(coalesce=0.05)
    for revision in (100, 101):
        hub.publish_delta(revision, [change(1, str(n)) for n in range(50)], [])
    assert [d.revision for d in hub._ring] == [101]
    assert hub._replayable(100) and not hub._replayable(99)


async def test_the_backlog_counts_what_it_forgets() -> None:
    hub = Hub(coalesce=0.05, backlog=3)
    for revision in range(1, 9):
        hub.publish_delta(revision, [change(1, "a"), change(1, "b")], [])
    assert (len(hub._ring), hub._buffered) == (3, 6)
