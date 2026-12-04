"""The disk scan's results: library folders, and the releases standing for
the ones no live torrent holds. See :mod:`tm.library.disk`."""

from __future__ import annotations

from typing import Any

from tm.models import DiskStatus
from tm.store.base import StoreBase, now, placeholders
from tm.store.releases import prune_empty_works

__all__ = ["DiskQueries"]

#: Torrents in these state groups are not a live copy: not seeding, or
#: unable to.
DEAD_STATES = ("paused", "errored")


class DiskQueries(StoreBase):
    """Mixed into :class:`tm.store.Store`."""

    async def live_content_paths(self) -> list[str]:
        """Where each live torrent's content is, as qBittorrent reports it.

        Live: on a tracker that is not retired, or on none, and in a state
        that seeds. The name comes from the ``.torrent`` where it was
        scanned, since qBittorrent's display name can be renamed."""
        rows = await self.fetch_all(
            f"""SELECT DISTINCT t.save_path, COALESCE(NULLIF(c.base_name, ''), t.name)
                FROM torrents t
                LEFT JOIN trackers k ON k.id = t.tracker_id
                LEFT JOIN torrent_content c ON c.infohash = t.infohash
                WHERE COALESCE(k.retired, 0) = 0
                  AND t.state_group NOT IN ({placeholders(len(DEAD_STATES))})
                  AND t.save_path != ''""",
            DEAD_STATES,
        )
        return [f"{save.rstrip('/')}/{name}" for save, name in rows]

    async def disk_scan_started(self, stamp: int) -> None:
        await self.execute("UPDATE disk_scan SET started_at = ?, error = '' WHERE id = 1", (stamp,))

    async def disk_scan_failed(self, error: str) -> None:
        await self.execute(
            "UPDATE disk_scan SET finished_at = ?, error = ? WHERE id = 1", (now(), error[:500])
        )

    async def record_disk_scan(self, report: Any) -> int:
        """Replace the disk items with what a scan found, and keep one
        release per item that has unseeded files. Returns how many releases
        were created and filed.

        A disk release is derived data: it is deleted once its item is gone
        or fully seeded again, whoever filed it.
        """
        stamp = now()
        fresh: dict[int, list[int]] = {}
        emptied: list[int] = []
        async with self.transaction() as conn:
            known = {
                row[0]: (row[1], row[2])
                for row in await (
                    await conn.execute("SELECT path, id, release_id FROM disk_items")
                ).fetchall()
            }
            seen: set[str] = set()
            for item in report.items:
                seen.add(item.path)
                current = known.get(item.path)
                release_id = current[1] if current else None
                if item.unseeded_files and release_id is None:
                    cursor = await conn.execute(
                        """INSERT INTO releases (name, size, file_count, origin, placed_by,
                                                 title_hint, created_at, updated_at)
                           VALUES (?, ?, ?, 'disk', '', ?, ?, ?)""",
                        (item.name, item.size, item.file_count, item.title_hint, stamp, stamp),
                    )
                    release_id = int(cursor.lastrowid or 0)
                    fresh.setdefault(item.subcategory_id, []).append(release_id)
                elif item.unseeded_files and release_id is not None:
                    await conn.execute(
                        "UPDATE releases SET size = ?, file_count = ?, updated_at = ? WHERE id = ?",
                        (item.size, item.file_count, stamp, release_id),
                    )
                elif release_id is not None:
                    emptied += await self._drop_disk_release(conn, release_id)
                    release_id = None
                await conn.execute(
                    """INSERT INTO disk_items (path, subcategory_id, name, title_hint, size,
                                               file_count, unseeded_size, unseeded_files,
                                               release_id, seen_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(path) DO UPDATE SET
                         subcategory_id = excluded.subcategory_id, name = excluded.name,
                         title_hint = excluded.title_hint, size = excluded.size,
                         file_count = excluded.file_count,
                         unseeded_size = excluded.unseeded_size,
                         unseeded_files = excluded.unseeded_files,
                         release_id = excluded.release_id, seen_at = excluded.seen_at""",
                    (
                        item.path,
                        item.subcategory_id,
                        item.name,
                        item.title_hint,
                        item.size,
                        item.file_count,
                        item.unseeded_size,
                        item.unseeded_files,
                        release_id,
                        stamp,
                    ),
                )
            for path, (item_id, release_id) in known.items():
                if path in seen:
                    continue
                if release_id is not None:
                    emptied += await self._drop_disk_release(conn, release_id)
                await conn.execute("DELETE FROM disk_items WHERE id = ?", (item_id,))
            await prune_empty_works(conn, sorted(set(emptied)))
            await conn.execute(
                """UPDATE disk_scan SET finished_at = ?, items = ?, torrents = ?, missing = ?,
                                        error = '' WHERE id = 1""",
                (now(), len(report.items), report.torrents, report.missing),
            )
        filed = 0
        for sub_id, ids in fresh.items():
            filed += (await self.assign_releases(ids, sub_id, placed_by="legacy")).assigned
        self.bump_revision()
        return filed

    @staticmethod
    async def _drop_disk_release(conn: Any, release_id: int) -> list[int]:
        row = await (
            await conn.execute(
                "SELECT work_id FROM releases WHERE id = ? AND origin = 'disk'", (release_id,)
            )
        ).fetchone()
        if row is None:
            return []
        await conn.execute("DELETE FROM releases WHERE id = ?", (release_id,))
        return [row[0]] if row[0] is not None else []

    async def unseeded_disk_items(self) -> list[Any]:
        """Items with files no live torrent holds, largest first."""
        from tm.library.disk import DiskItem

        rows = await self.fetch_all(
            """SELECT path, subcategory_id, name, title_hint, size, file_count,
                      unseeded_size, unseeded_files
               FROM disk_items WHERE unseeded_files > 0 ORDER BY unseeded_size DESC, path"""
        )
        return [DiskItem(*row) for row in rows]

    async def disk_status(self) -> DiskStatus:
        row = await self.fetch_one(
            "SELECT started_at, finished_at, items, torrents, missing, error FROM disk_scan"
        )
        totals = await self.fetch_one(
            """SELECT COUNT(*), COALESCE(SUM(unseeded_size), 0)
               FROM disk_items WHERE unseeded_files > 0"""
        )
        status = DiskStatus()
        if row is not None:
            status.started_at, status.finished_at = row[0], row[1]
            status.items, status.torrents, status.missing, status.error = row[2:6]
            status.running = row[0] > row[1]
        if totals is not None:
            status.unseeded_items, status.unseeded_size = totals[0], totals[1]
        return status
