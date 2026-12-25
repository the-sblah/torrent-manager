"""Server-sent events: store changes pushed to browsers.

The data flow is one-directional, so SSE beats WebSockets here: it is plain
HTTP, reconnects on its own with ``Last-Event-ID``, and needs no framing
library. Commands travel over ordinary POSTs, where their status codes are
useful.

Two things the hub does *not* do, both deliberate. It never queries the
store — a change arrives carrying the full row, so each subscriber can
evaluate its own filter without a database round trip per client per delta.
And it never blocks on a slow client: a browser that cannot keep up is
dropped and reconnects with ``Last-Event-ID``, which is cheaper for
everyone than stalling the poller behind it.

The Go build guarded all of this with a mutex. One asyncio event loop
removes that need — nothing here runs concurrently with itself — so the
locking is gone rather than translated. What remains is the queue depth,
which is what actually bounds a slow consumer.
"""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections import deque
from collections.abc import AsyncIterator
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

from tm import logging as tm_logging
from tm import metrics
from tm.models import Torrent, TorrentRef
from tm.store import Filter

__all__ = [
    "EVENT_ACTION",
    "EVENT_CONTENT",
    "EVENT_CROSS_SEED",
    "EVENT_INSTANCE",
    "EVENT_RESYNC",
    "EVENT_SHUTDOWN",
    "EVENT_TORRENTS",
    "EVENT_TRACKER",
    "RECONNECT_MS",
    "Change",
    "Client",
    "Hub",
    "parse_last_event_id",
]

#: Event names, mirrored in the frontend's stream.js.
EVENT_TORRENTS = "torrents"
EVENT_INSTANCE = "instance"
EVENT_TRACKER = "tracker"
EVENT_ACTION = "action"
EVENT_RESYNC = "resync"
EVENT_CONTENT = "content"
#: A cross-seed run moved on, or a match changed.
EVENT_CROSS_SEED = "cross_seed"
#: The server is going away: close the stream, and come back later.
EVENT_SHUTDOWN = "shutdown"

#: How long a browser waits before reconnecting, in milliseconds — after a
#: shutdown announced by EVENT_SHUTDOWN, and also, through the SSE `retry:`
#: field, after a connection simply drops, as when the process is killed.
#: A restart takes seconds; retrying every three, the browser default, only
#: fills the log of whatever proxy sits in front.
RECONNECT_MS = 10_000

#: How many published deltas are retained for reconnects: about a minute at
#: the default poll interval.
DEFAULT_BACKLOG = 20
#: How many torrent changes they may hold in all, each a full row. A delta
#: carries everything that moved in one poll, thousands of rows when polls are
#: far apart, so their number alone bounds nothing.
MAX_BUFFERED_CHANGES = 5_000
#: How long deltas are still kept once the last client has left, in seconds.
#: It may only have lost its connection, and be back for what it missed.
LINGER = 60.0
#: Minimum gap between flushes to one client, so a burst on a busy instance
#: cannot flood a slow browser.
DEFAULT_COALESCE = 0.5
#: Queue depth before a client is considered hopeless.
CLIENT_QUEUE_SIZE = 64


@dataclass(slots=True)
class Change:
    """One torrent update: the fields that actually moved, plus the full row
    so each subscriber can evaluate its own filter locally."""

    fields: dict[str, Any]
    full: Torrent


@dataclass(slots=True)
class _BufferedDelta:
    revision: int
    changes: list[Change]
    removed: list[TorrentRef]


def frame(event: str, event_id: int, data: Any) -> str:
    """Render one SSE frame."""
    out = f"event: {event}\n"
    if event_id:
        out += f"id: {event_id}\n"
    out += f"data: {json.dumps(data, separators=(',', ':'))}\n\n"
    return out


def parse_last_event_id(value: str) -> int:
    try:
        return int(value.strip())
    except (ValueError, AttributeError):
        return 0


# eq=False keeps identity hashing. A dataclass generates __eq__, which sets
# __hash__ to None, and the hub holds clients in a set — so without this the
# very first subscriber raises "unhashable type" *after* the 200 has already
# been sent, and the stream silently yields nothing.
@dataclass(eq=False)
class Client:
    """One browser connection. Two are never equal: they are connections,
    not values."""

    hub: Hub
    filter: Filter
    queue: asyncio.Queue[str] = field(
        default_factory=lambda: asyncio.Queue(maxsize=CLIENT_QUEUE_SIZE)
    )
    pending: dict[tuple[int, str], dict[str, Any]] = field(default_factory=dict)
    removed: set[tuple[int, str]] = field(default_factory=set)
    revision: int = 0
    closed: bool = False
    # Set by a shutdown: send what is queued, then end the stream.
    finishing: bool = False

    def offer(self, delta: _BufferedDelta) -> None:
        """Accumulate what this client cares about. Flushed on a timer."""
        for change in delta.changes:
            if not self.filter.matches(change.full):
                continue
            key = (change.full.instance, change.full.hash)
            self.pending.setdefault(key, {}).update(change.fields)
            self.removed.discard(key)
        for ref in delta.removed:
            key = (ref.instance, ref.hash)
            self.removed.add(key)
            self.pending.pop(key, None)
        self.revision = max(self.revision, delta.revision)

    def take(self) -> str | None:
        """Drain the accumulator into one frame, or None if nothing changed."""
        if not self.pending and not self.removed:
            return None
        payload: dict[str, Any] = {}
        if self.pending:
            payload["changed"] = list(self.pending.values())
        if self.removed:
            payload["removed"] = [
                {"instance": instance, "hash": h} for instance, h in sorted(self.removed)
            ]
        self.pending.clear()
        self.removed.clear()
        return frame(EVENT_TORRENTS, self.revision, payload)

    def send(self, text: str) -> None:
        """Enqueue a frame, dropping the client if it cannot keep up."""
        if self.closed:
            return
        try:
            self.queue.put_nowait(text)
        except asyncio.QueueFull:
            metrics.sse_dropped.inc()
            self.close()

    def close(self) -> None:
        self.closed = True
        # Wake the reader so its generator can finish rather than hang on
        # an empty queue forever.
        with suppress(asyncio.QueueFull):
            self.queue.put_nowait("")


class Hub:
    """Fans changes out to clients. It only forwards: it never queries the
    store."""

    def __init__(
        self,
        coalesce: float = DEFAULT_COALESCE,
        backlog: int = DEFAULT_BACKLOG,
        start_revision: int = 0,
    ) -> None:
        self._log = tm_logging.get("sse")
        self._interval = coalesce if coalesce > 0 else DEFAULT_COALESCE
        self._clients: set[Client] = set()
        self._ring: deque[_BufferedDelta] = deque(
            maxlen=backlog if backlog > 0 else DEFAULT_BACKLOG
        )
        self._buffered = 0
        # The store's revision when this process started. Anything below it
        # was issued by a previous process, whose deltas are gone.
        # So are those of this one that :meth:`skip_delta` was told of.
        self._start_revision = start_revision
        self._last_left = -math.inf
        self._shutting_down = False

    @property
    def client_count(self) -> int:
        return len(self._clients)

    @property
    def listening(self) -> bool:
        """Whether a delta could still reach somebody. Publishing one takes
        a full row per torrent from the database, for nothing otherwise."""
        return bool(self._clients) or time.monotonic() - self._last_left < LINGER

    # ── Publishing ───────────────────────────────────────────────────────

    def skip_delta(self, revision: int) -> None:
        """Note a change that was not published, because nobody listens. A
        client that comes back from before it is told to resync."""
        self._ring.clear()
        self._buffered = 0
        self._start_revision = revision

    def publish_delta(
        self, revision: int, changes: list[Change], removed: list[TorrentRef]
    ) -> None:
        """Fan a torrent change set out to every matching client."""
        if not changes and not removed:
            return
        delta = _BufferedDelta(revision=revision, changes=changes, removed=removed)
        self._remember(delta)
        metrics.sse_events.labels(event=EVENT_TORRENTS).inc()
        for client in list(self._clients):
            client.offer(delta)

    def _remember(self, delta: _BufferedDelta) -> None:
        if len(self._ring) == self._ring.maxlen:
            self._forget_oldest()
        self._ring.append(delta)
        self._buffered += len(delta.changes)
        # The newest stays whatever its size: it is what tells a client that
        # missed the others to resync.
        while self._buffered > MAX_BUFFERED_CHANGES and len(self._ring) > 1:
            self._forget_oldest()

    def _forget_oldest(self) -> None:
        self._buffered -= len(self._ring.popleft().changes)

    def publish(self, event: str, revision: int, data: Any) -> None:
        """Send a non-torrent event to every client, unfiltered.

        Instance status, tracker changes and scan progress are not
        per-torrent, so no filter applies and they go out immediately
        rather than waiting for the coalescing tick.
        """
        text = frame(event, revision, data)
        metrics.sse_events.labels(event=event).inc()
        for client in list(self._clients):
            client.send(text)

    # ── Subscribing ──────────────────────────────────────────────────────

    async def stream(self, f: Filter, last_id: int = 0) -> AsyncIterator[str]:
        """Yield SSE frames for one connection.

        A ``Last-Event-ID`` that cannot be caught up on yields a resync
        event rather than a silently incomplete stream: the client refetches
        and is correct, instead of quietly showing stale rows forever.
        """
        if self._shutting_down:
            # Connected in the moment between the announcement and the
            # socket closing: told the same thing, straight away.
            yield _shutdown_frame()
            return
        client = Client(hub=self, filter=f)
        self._clients.add(client)
        metrics.sse_clients.set(len(self._clients))
        try:
            # An immediate frame so proxies flush headers and the browser
            # fires onopen rather than waiting for the first change. The
            # retry field sets how long the browser waits before it
            # reconnects on its own, should the connection drop unannounced.
            yield f"retry: {RECONNECT_MS}\n: connected\n\n"

            if last_id > 0:
                if not self._replayable(last_id):
                    yield frame(EVENT_RESYNC, 0, {"reason": "revision_gap"})
                else:
                    for delta in self._ring:
                        if delta.revision > last_id:
                            client.offer(delta)
                    caught_up = client.take()
                    if caught_up:
                        yield caught_up

            while not client.closed:
                try:
                    text = await asyncio.wait_for(client.queue.get(), timeout=self._interval)
                    if text:
                        yield text
                except TimeoutError:
                    pass
                if client.finishing and client.queue.empty():
                    break
                pending = client.take()
                if pending:
                    yield pending
        finally:
            client.closed = True
            self._clients.discard(client)
            self._last_left = time.monotonic()
            metrics.sse_clients.set(len(self._clients))

    def _replayable(self, last_id: int) -> bool:
        """Whether the ring still holds everything after *last_id*.

        An id below this process's start revision came from a previous
        process, whose buffered deltas died with it. Treating that as
        replayable is how a browser left open across a restart ends up
        showing stale rows forever — the revision counter is seeded from the
        wall clock precisely so this case is detectable.
        """
        if last_id < self._start_revision:
            return False
        if not self._ring:
            return True
        return self._ring[0].revision <= last_id + 1

    def shutdown(self) -> int:
        """Tell every browser the server is going, and end their streams.

        Called as shutdown *begins*. uvicorn waits for open connections
        before it runs the application's own shutdown, and an event stream
        never finishes by itself — so without this each open tab held the
        process until the grace period ran out and was cancelled. Now each
        stream sends one last frame and returns, its connection closes, and
        the browser comes back once the next server is up. Returns how many
        streams were told.
        """
        self._shutting_down = True
        text = _shutdown_frame()
        clients = list(self._clients)
        for client in clients:
            client.send(text)
            client.finishing = True
        if clients:
            self._log.info("told browsers the server is stopping", streams=len(clients))
        return len(clients)

    def close(self) -> None:
        for client in list(self._clients):
            client.close()
        self._clients.clear()
        metrics.sse_clients.set(0)


def _shutdown_frame() -> str:
    return frame(EVENT_SHUTDOWN, 0, {"retry_ms": RECONNECT_MS})
