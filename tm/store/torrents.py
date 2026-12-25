"""Torrent reads and the poller's writes."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field
from itertools import batched
from typing import TYPE_CHECKING, Any

from tm.models import Torrent, TorrentRef, TrackerRef, state_group
from tm.store.base import NotFoundError, StoreBase, now, placeholders, split_tags
from tm.store.deferred import live_sql
from tm.store.filter import Cursor, Filter, decode_cursor, encode_cursor

if TYPE_CHECKING:
    from tm.store.deferred import Reported

__all__ = ["TorrentPage", "TorrentQueries"]

#: The read shape: every column the API returns, plus the tracker join.
#: cross_seed_count is filled separately, per page.
TORRENT_COLUMNS = """
    SELECT t.instance_id, i.name, t.infohash, t.infohash_v2, t.name, t.size, t.progress,
           t.state, t.state_group, t.dl_speed, t.up_speed, t.downloaded, t.uploaded,
           t.ratio, t.eta_s, t.added_on, t.completion_on, t.seeding_time_s, t.category,
           t.tags, t.save_path, t.tracker_msg, t.unregistered, t.risk, t.risk_reason,
           t.stale, COALESCE(k.slug,''), COALESCE(k.name,''), COALESCE(n.body,''),
           COALESCE(ct.layout_key,''), t.public_trackers"""

_TORRENT_JOINS = """
    FROM torrents t
    JOIN instances i ON i.id = t.instance_id
    LEFT JOIN trackers k ON k.id = t.tracker_id
    LEFT JOIN notes n ON n.instance_id = t.instance_id AND n.infohash = t.infohash
    LEFT JOIN torrent_content ct ON ct.infohash = t.infohash"""

TORRENT_SELECT = TORRENT_COLUMNS + _TORRENT_JOINS

#: The same joins with no columns, for COUNT. It has to carry every join the
#: filter can reference or a tracker/content predicate would fail to parse.
TORRENT_FROM = """
    FROM torrents t
    JOIN instances i ON i.id = t.instance_id
    LEFT JOIN trackers k ON k.id = t.tracker_id
    LEFT JOIN torrent_content ct ON ct.infohash = t.infohash"""


#: Torrents per statement batch, so a full update of a large instance does
#: not build every row at once.
CHUNK = 500

_UPSERT = """
    INSERT INTO torrents (instance_id, infohash, infohash_v2, name, size, progress,
        state, state_group, dl_speed, up_speed, downloaded, uploaded, ratio, eta_s,
        added_on, completion_on, seeding_time_s, category, tags, save_path,
        first_seen_at, updated_at)
    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    ON CONFLICT(instance_id, infohash) DO UPDATE SET
        progress=excluded.progress, state=excluded.state,
        state_group=excluded.state_group, dl_speed=excluded.dl_speed,
        up_speed=excluded.up_speed, downloaded=excluded.downloaded,
        uploaded=excluded.uploaded, ratio=excluded.ratio, eta_s=excluded.eta_s,
        completion_on=excluded.completion_on,
        seeding_time_s=excluded.seeding_time_s, category=excluded.category,
        tags=excluded.tags, save_path=excluded.save_path, stale=0,
        updated_at=excluded.updated_at"""

#: Apart from the rest because SQLite rewrites the index of every column an
#: UPDATE names, and runs the search trigger, even for an unchanged value.
_UPDATE_IDENTITY = """
    UPDATE torrents SET infohash_v2 = ?3, name = ?4, size = ?5, added_on = ?6, updated_at = ?7
    WHERE instance_id = ?1 AND infohash = ?2
      AND (infohash_v2 != ?3 OR name != ?4 OR size != ?5 OR added_on != ?6)"""


def _row(instance_id: int, t: Reported) -> tuple[Any, ...]:
    """A torrent as :data:`_UPSERT` takes it."""
    timestamp = now()
    return (
        instance_id,
        t.hash,
        t.hash_v2,
        t.name,
        t.size,
        t.progress,
        t.state,
        state_group(t.state),
        t.dl_speed,
        t.up_speed,
        t.downloaded,
        t.uploaded,
        t.ratio,
        t.eta,
        t.added_on,
        t.completion_on,
        t.seeding_time,
        t.category,
        ",".join(t.tags),
        t.save_path,
        timestamp,
        timestamp,
    )


def scan_torrent(row: sqlite3.Row) -> Torrent:
    t = Torrent(
        instance=row[0],
        instance_name=row[1],
        hash=row[2],
        hash_v2=row[3] or "",
        name=row[4],
        size=row[5],
        progress=row[6],
        state=row[7],
        state_group=row[8],
        dl_speed=row[9],
        up_speed=row[10],
        downloaded=row[11],
        uploaded=row[12],
        ratio=row[13],
        eta=row[14],
        added_on=row[15],
        completion_on=row[16],
        seeding_time=row[17],
        category=row[18],
        tags=split_tags(row[19] or ""),
        save_path=row[20],
        unregistered=bool(row[22]),
        risk=row[23],
        risk_reason=row[24] or "",
        stale=bool(row[25]),
        note=row[28] or "",
        content_key=row[29] or "",
        public_trackers=bool(row[30]),
    )
    tracker_msg, tracker_slug, tracker_name = row[21] or "", row[26] or "", row[27] or ""
    if tracker_slug or tracker_msg:
        t.tracker = TrackerRef(slug=tracker_slug, name=tracker_name, message=tracker_msg)
    return t


@dataclass(slots=True)
class TorrentPage:
    """One page of results plus what the UI needs to page on."""

    items: list[Torrent] = field(default_factory=list)
    next_cursor: str = ""
    total: int = 0
    revision: int = 0


class TorrentQueries(StoreBase):
    """Mixed into :class:`tm.store.Store`."""

    # ── Writes from the poller ───────────────────────────────────────────

    async def upsert_torrents(self, instance_id: int, torrents: Sequence[Reported]) -> None:
        """Write a batch of full torrent rows for one instance.

        The poller sends complete objects: it already holds the instance's
        full view in order to apply qBittorrent's partial sync deltas, so
        the store never has to read-modify-write.

        Most reports only say that a clock moved, or a transfer. Those are
        held in memory for a while and nothing is written now; see
        :mod:`tm.store.deferred`.
        """
        if not torrents:
            return
        urgent = self._hold_live(instance_id, torrents)
        if urgent:
            async with self.transaction(lambda: self._hold_written(instance_id, urgent)) as conn:
                for chunk in batched(urgent, CHUNK):
                    await conn.executemany(_UPSERT, [_row(instance_id, t) for t in chunk])
                    await conn.executemany(
                        _UPDATE_IDENTITY,
                        [
                            (instance_id, t.hash, t.hash_v2, t.name, t.size, t.added_on, now())
                            for t in chunk
                        ],
                    )
        self.bump_revision()

    async def delete_torrents(self, instance_id: int, hashes: list[str]) -> None:
        """Remove mirrored rows that vanished from an instance."""
        if not hashes:
            return
        async with self.transaction(lambda: self._drop_held(instance_id, hashes)) as conn:
            await conn.execute(
                f"DELETE FROM torrents WHERE instance_id = ? AND infohash IN ({placeholders(len(hashes))})",
                [instance_id, *hashes],
            )
        self.bump_revision()

    async def instance_hashes(self, instance_id: int) -> set[str]:
        """Every mirrored hash for an instance.

        This is how a full resync works out what disappeared while it was
        not looking.
        """
        rows = await self.fetch_all(
            "SELECT infohash FROM torrents WHERE instance_id = ?", (instance_id,)
        )
        return {row[0] for row in rows}

    # ── Reads ────────────────────────────────────────────────────────────

    async def query_torrents(self, f: Filter) -> TorrentPage:
        """The main read: filter, sort, keyset-paginate."""
        page = TorrentPage(revision=self.revision)
        column, desc, _ = f.resolve_sort()
        where_sql, args = f.where()

        page.total = int(
            await self.fetch_value(f"SELECT COUNT(*) {TORRENT_FROM}{where_sql}", args, default=0)
        )

        limit = f.effective_limit()
        # The sort value as the database saw it goes in the cursor: a live
        # column may move on before the row is read here.
        sql = f"{TORRENT_COLUMNS}, {column} {_TORRENT_JOINS}{where_sql}"
        params = list(args)

        if f.cursor:
            cursor = decode_cursor(f.cursor)
            cmp = "<" if desc else ">"
            # Keyset comparison on (sort column, instance, hash). The tuple
            # is unique, so pages cannot repeat or skip a row.
            clause = (
                f"({column} {cmp} ? OR ({column} = ? AND "
                f"(t.instance_id {cmp} ? OR (t.instance_id = ? AND t.infohash {cmp} ?))))"
            )
            sql += (" AND " if where_sql else " WHERE ") + clause
            params += [cursor.value, cursor.value, cursor.instance, cursor.instance, cursor.hash]

        direction = "DESC" if desc else "ASC"
        sql += (
            f" ORDER BY {column} {direction}, t.instance_id {direction},"
            f" t.infohash {direction} LIMIT ?"
        )
        params.append(limit + 1)

        rows = await self.fetch_all(sql, params)
        page.items = [self._with_live(scan_torrent(row)) for row in rows]

        if len(page.items) > limit:
            page.items = page.items[:limit]
            last, value = page.items[-1], rows[limit - 1][-1]
            page.next_cursor = encode_cursor(
                Cursor(value="" if value is None else value, instance=last.instance, hash=last.hash)
            )
        await self._attach_cross_seed(page.items)
        return page

    async def _attach_cross_seed(self, items: list[Torrent]) -> None:
        """Fill cross_seed_count for a page.

        Doing it per page, against the infohash index, keeps the main query
        from carrying a correlated subquery for 100k rows.
        """
        if not items:
            return
        hashes = list({t.hash for t in items})
        rows = await self.fetch_all(
            f"SELECT infohash, COUNT(*) FROM torrents "
            f"WHERE infohash IN ({placeholders(len(hashes))}) GROUP BY infohash",
            hashes,
        )
        counts = {row[0]: row[1] for row in rows}
        for item in items:
            item.cross_seed_count = counts.get(item.hash, 0)

    async def holders(self, infohash: str) -> list[tuple[int, str]]:
        """(instance id, name) of every instance holding this infohash."""
        rows = await self.fetch_all(
            """SELECT i.id, i.name FROM torrents t JOIN instances i ON i.id = t.instance_id
               WHERE t.infohash = ? ORDER BY i.name""",
            (infohash.lower(),),
        )
        return [(int(r[0]), str(r[1])) for r in rows]

    async def get_torrent(self, ref: TorrentRef) -> Torrent:
        """Read one torrent by its identity."""
        row = await self.fetch_one(
            TORRENT_SELECT + " WHERE t.instance_id = ? AND t.infohash = ?",
            (ref.instance, ref.hash),
        )
        if row is None:
            raise NotFoundError(f"no torrent {ref.hash} on instance {ref.instance}")
        torrent = self._with_live(scan_torrent(row))
        torrent.cross_seed_count = int(
            await self.fetch_value(
                "SELECT COUNT(*) FROM torrents WHERE infohash = ?", (torrent.hash,), default=0
            )
        )
        return torrent

    async def torrents_by_hashes(self, instance_id: int, hashes: list[str]) -> list[Torrent]:
        """Enriched rows for a set of hashes on one instance.

        The poller calls this after upserting so the change set it
        publishes carries tracker attribution and risk, which live only in
        the database and which subscribers filter on.
        """
        if not hashes:
            return []
        rows = await self.fetch_all(
            TORRENT_SELECT
            + f" WHERE t.instance_id = ? AND t.infohash IN ({placeholders(len(hashes))})",
            [instance_id, *hashes],
        )
        items = [self._with_live(scan_torrent(row)) for row in rows]
        await self._attach_cross_seed(items)
        return items

    async def existing_refs(
        self, refs: list[TorrentRef]
    ) -> tuple[list[TorrentRef], list[TorrentRef]]:
        """Split refs into those actually mirrored and those missing.

        Every write path calls this first: an unknown target fails the
        request before anything is sent to an instance.
        """
        found: list[TorrentRef] = []
        missing: list[TorrentRef] = []
        for ref in refs:
            row = await self.fetch_one(
                "SELECT 1 FROM torrents WHERE instance_id = ? AND infohash = ?",
                (ref.instance, ref.hash),
            )
            (found if row is not None else missing).append(ref)
        return found, missing

    async def cross_seed_instances(self, torrent_hash: str) -> list[int]:
        """Which instances already hold a hash, used to offer cross-seeding
        instead of a duplicate add."""
        rows = await self.fetch_all(
            "SELECT instance_id FROM torrents WHERE infohash = ?", (torrent_hash,)
        )
        return [row[0] for row in rows]

    async def set_note(self, ref: TorrentRef, body: str) -> None:
        """Store an operator annotation. An empty body deletes it."""
        if not body.strip():
            await self.execute(
                "DELETE FROM notes WHERE instance_id = ? AND infohash = ?",
                (ref.instance, ref.hash),
            )
            return
        await self.execute(
            """INSERT INTO notes (instance_id, infohash, body, updated_at) VALUES (?,?,?,?)
               ON CONFLICT(instance_id, infohash) DO UPDATE SET body=excluded.body,
                   updated_at=excluded.updated_at""",
            (ref.instance, ref.hash, body, now()),
        )

    async def find_by_size(self, size: int) -> list[Torrent]:
        """Torrents of exactly this size.

        The first half of the cross-seed candidate heuristic: an exact size
        match narrows tens of thousands of rows to a handful, and the caller
        then compares normalised names. It is a prompt for the operator,
        never an automatic action.
        """
        if size <= 0:
            return []
        rows = await self.fetch_all(TORRENT_SELECT + " WHERE t.size = ?", (size,))
        return [self._with_live(scan_torrent(row)) for row in rows]

    async def distinct_values(self, column: str) -> list[str]:
        """Distinct categories or save paths, for the filter bar's pickers."""
        if column not in ("category", "save_path", "state"):
            raise NotFoundError(f"not a facetable column: {column}")
        value = live_sql(column) if column == "state" else column
        rows = await self.fetch_all(
            f"SELECT DISTINCT {value} FROM torrents t WHERE {column} != '' ORDER BY 1"
        )
        return [row[0] for row in rows]

    async def all_tags(self) -> list[str]:
        """Every tag in use across all instances."""
        rows = await self.fetch_all("SELECT tags FROM torrents WHERE tags != ''")
        seen: set[str] = set()
        for row in rows:
            seen.update(split_tags(row[0]))
        return sorted(seen)

    async def mark_unregistered(
        self, instance_id: int, hashes: list[str], unregistered: bool, message: str
    ) -> None:
        """Record what a tracker said about a torrent."""
        if not hashes:
            return
        await self.execute(
            f"UPDATE torrents SET unregistered = ?, tracker_msg = ? "
            f"WHERE instance_id = ? AND infohash IN ({placeholders(len(hashes))})",
            [unregistered, message, instance_id, *hashes],
        )
        self.bump_revision()

    async def _row_count(self, table: str) -> int:
        """Used by tests and `tm doctor`; not part of the read path."""
        value: Any = await self.fetch_value(f"SELECT COUNT(*) FROM {table}", default=0)
        return int(value)
