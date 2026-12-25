"""Writes held in memory for a while, to spare the disk.

SQLite writes whole pages, twice: to the write-ahead log, then to the
database. At every poll, a good part of the seeding torrents is reported only
because their seeding time moved, so writing each report as it comes costs
gigabytes a day for a few bytes of news.

So the *live columns* of ``torrents`` wait in memory, and
:meth:`DeferredWrites.persist`, which the poller calls every few minutes,
writes them at two paces:

- what a transfer moves, :data:`TRANSFER_COLUMNS`, each time;
- the clocks, :data:`CLOCK_COLUMNS`, every :data:`CLOCKS_HOLD` seconds. They
  move by themselves in every seeding torrent. When a torrent's announces were
  last read is written along with them.

What decides something does not wait. A torrent that comes, goes, completes
or enters another group of states is in the database before it is published,
and so is any change to a column that is not live. The first byte of a torrent
and an upload or a seeding time that falls are written at once too: another
process would go on reading that nothing is owed.

A reader of this store never sees the difference, and never causes a write.
Rows read back get the live columns laid over them, and SQL that sums, sorts
or filters on one goes through :func:`live_sql`. Another process on the same
file, the CLI for instance, sees what was last written. A killed process
loses the rest, and reads it again from the instance at its next poll.

There is one entry per torrent. It stays after it is written, so a row read
just before a write is never shown older than it was; torrents that leave the
mirror take theirs along.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from itertools import batched
from operator import attrgetter
from typing import TYPE_CHECKING, Any, NamedTuple

import aiosqlite

from tm.models import Torrent, TorrentRef, state_group
from tm.store.base import StoreBase, monotonic, now

if TYPE_CHECKING:
    from tm.qbit.view import Torrent as ViewTorrent

    #: A torrent as its instance reports it. The poller hands over those of its
    #: view, which spares a copy of each at every poll. They must stay as they
    #: are until the call returns: what is held is read from them again then.
    Reported = Torrent | ViewTorrent

__all__ = ["CLOCKS_HOLD", "LIVE_COLUMNS", "DeferredWrites", "Held", "live_sql"]

TRANSFER_COLUMNS = (
    "dl_speed",
    "up_speed",
    "downloaded",
    "uploaded",
    "ratio",
    "progress",
    "state",
)
CLOCK_COLUMNS = ("eta_s", "seeding_time_s")
LIVE_COLUMNS = TRANSFER_COLUMNS + CLOCK_COLUMNS

#: How long the clocks may wait, in seconds.
CLOCKS_HOLD = 60 * 60
#: Torrents handled per statement batch, so that a flush does not build one
#: large list of parameters.
CHUNK = 500


class Held(NamedTuple):
    """The live columns of one torrent, in the order of :data:`LIVE_COLUMNS`
    and named as its attributes, and the others as they were written."""

    dl_speed: int
    up_speed: int
    downloaded: int
    uploaded: int
    ratio: float
    progress: float
    state: str
    eta: int
    seeding_time: int
    written: tuple[Any, ...]

    @classmethod
    def of(cls, t: Reported) -> Held:
        return cls._make((*_live(t), (*_others(t), *t.tags)))

    def may_wait(self, before: Held | None) -> bool:
        """Whether nothing changed since *before* that has to be written now."""
        return (
            before is not None
            and self.written == before.written
            and (self.state == before.state or state_group(self.state) == state_group(before.state))
            and (self.progress >= 1) == (before.progress >= 1)
            and (self.progress > 0) == (before.progress > 0)
            and (self.downloaded > 0) == (before.downloaded > 0)
            and self.uploaded >= before.uploaded
            and self.seeding_time >= before.seeding_time
        )


_live = attrgetter(*Held._fields[:-1])
_others = attrgetter(
    "hash_v2", "name", "size", "added_on", "completion_on", "category", "save_path"
)


def _update(moved: tuple[str, ...]) -> str:
    """Write the live columns of a torrent if one of *moved* differs. The
    parameters are the instance, the infohash, then every live column."""
    number = {column: n for n, column in enumerate(LIVE_COLUMNS, start=3)}
    return (
        f"UPDATE torrents SET {', '.join(f'{c} = ?{number[c]}' for c in LIVE_COLUMNS)}"
        " WHERE instance_id = ?1 AND infohash = ?2"
        f" AND ({' OR '.join(f'{c} != ?{number[c]}' for c in moved)})"
    )


def live_sql(column: str) -> str:
    """The SQL for a live column as it is now, held in memory or not, where
    ``torrents`` is ``t``."""
    return f"live(t.instance_id, t.infohash, {LIVE_COLUMNS.index(column)}, t.{column})"


class DeferredWrites(StoreBase):
    """Mixed into :class:`tm.store.Store`."""

    def _sql_functions(self) -> dict[str, Any]:
        """What each connection can call. They run in its own thread, and only
        ever look one entry up."""

        def live(instance_id: int, infohash: str, column: int, stored: Any) -> Any:
            held = self._live.get(instance_id, {}).get(infohash)
            return stored if held is None else held[column]

        def trackers_read(instance_id: int, infohash: str, stored: int) -> int:
            return self._trackers_read.get((instance_id, infohash), stored)

        return {"live": live, "trackers_read": trackers_read}

    # ── Whose they are ───────────────────────────────────────────────────

    def _note_instances(self, created: dict[int, int]) -> None:
        """Drop what is held for instances that another process removed, even
        if it gave their id to a new one since."""
        for instance_id in {*self._live, *self._sampled, *(k[0] for k in self._trackers_read)}:
            at = created.get(instance_id)
            if at is None or self._instances_created.get(instance_id, at) != at:
                self.forget_held(instance_id)
        self._instances_created = created

    async def _check_instances(self, conn: aiosqlite.Connection) -> None:
        """Run it in the transaction that writes, so that no instance can go
        in between."""
        cursor = await conn.execute("SELECT id, created_at FROM instances")
        self._note_instances({row[0]: row[1] for row in await cursor.fetchall()})

    async def _check_torrents(self, conn: aiosqlite.Connection, instance_id: int) -> None:
        """Drop what is held for torrents that another process removed, so
        that one its instance still has is written again when reported."""
        cursor = await conn.execute(
            "SELECT infohash FROM torrents WHERE instance_id = ?", (instance_id,)
        )
        known = {row[0] for row in await cursor.fetchall()}
        self._drop_held(instance_id, self._live.get(instance_id, {}).keys() - known)

    def forget_held(self, instance_id: int) -> None:
        """Drop everything held for an instance."""
        self._live.pop(instance_id, None)
        self._sampled.pop(instance_id, None)
        self._trackers_read = {
            k: at for k, at in self._trackers_read.items() if k[0] != instance_id
        }

    # ── Live columns ─────────────────────────────────────────────────────

    def _hold_live(self, instance_id: int, torrents: Sequence[Reported]) -> list[Reported]:
        """Hold the live columns of those of *torrents* that may wait. Returns
        the others: they have to be written now, and until they are, readers
        go on with their rows and what is held of them."""
        held = self._live.setdefault(instance_id, {})
        urgent: list[Reported] = []
        for t in torrents:
            new = Held.of(t)
            if new.may_wait(held.get(t.hash)):
                held[t.hash] = new
            else:
                urgent.append(t)
        return urgent

    def _hold_written(self, instance_id: int, torrents: Iterable[Reported]) -> None:
        """Hold the live columns of torrents just written."""
        self._live.setdefault(instance_id, {}).update((t.hash, Held.of(t)) for t in torrents)

    def _drop_held(self, instance_id: int, hashes: Iterable[str]) -> None:
        """Drop what is held for some torrents of an instance."""
        held, sampled = self._live.get(instance_id, {}), self._sampled.get(instance_id, {})
        for infohash in hashes:
            held.pop(infohash, None)
            sampled.pop(infohash, None)
            self._trackers_read.pop((instance_id, infohash), None)

    def _write_next_reports(self, instance_id: int) -> None:
        """Have the next report of each torrent written, whatever it says."""
        held = self._live.get(instance_id, {})
        for infohash, last in held.items():
            held[infohash] = last._replace(written=())

    def _with_live(self, t: Torrent) -> Torrent:
        """Lay the live columns still held over a row just read."""
        held = self._live.get(t.instance, {}).get(t.hash)
        if held is not None:
            for attribute, value in zip(Held._fields[:-1], held, strict=False):
                setattr(t, attribute, value)
            # The row may be from just before a write, and its state from after.
            t.state_group = state_group(t.state)
        return t

    def _hold_trackers_read(self, ref: TorrentRef) -> None:
        self._trackers_read[(ref.instance, ref.hash)] = now()

    # ── Writing them ─────────────────────────────────────────────────────

    async def persist(self, *, everything: bool = False) -> None:
        """Write what transfers moved, and the clocks too once they are due or
        when *everything* must go."""
        if not (self._live or self._trackers_read):
            return
        # Monotonic: setting the system clock back must not delay them.
        clocks = everything or monotonic() - self._clocks_written >= CLOCKS_HOLD
        update = _update(LIVE_COLUMNS if clocks else TRANSFER_COLUMNS)
        read = dict(self._trackers_read) if clocks else {}
        # One transaction: torrents sit in no particular order in the table,
        # so several would each rewrite most of its pages.
        async with self.transaction() as conn:
            await self._check_instances(conn)
            for instance_id, held in list(self._live.items()):
                await self._check_torrents(conn, instance_id)
                for chunk in batched(list(held.items()), CHUNK):
                    rows = [(instance_id, infohash, *last[:-1]) for infohash, last in chunk]
                    await conn.executemany(update, rows)
            await conn.executemany(
                "UPDATE torrents SET trackers_at = MAX(trackers_at, ?)"
                " WHERE instance_id = ? AND infohash = ?",
                [(at, *key) for key, at in read.items() if key in self._trackers_read],
            )
        if clocks:
            self._clocks_written = monotonic()
        for key, at in read.items():
            if self._trackers_read.get(key) == at:
                del self._trackers_read[key]
