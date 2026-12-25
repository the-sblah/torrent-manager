"""Samples, hourly rollups, the dashboard summary and retention."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from tm.models import Sample, TorrentRef
from tm.store.base import StoreBase, StoreError, now
from tm.store.deferred import live_sql

if TYPE_CHECKING:
    from tm.store.deferred import Reported

__all__ = ["SAMPLE_BUCKET", "HistoryQueries", "RollupPoint", "Stats"]

#: The history resolution. Five minutes is fine enough to give a 72-hour
#: seeding window a believable slope, which is what the risk projection
#: needs, and coarse enough that a 3-second poll costs at most one row per
#: torrent per bucket rather than one per poll.
SAMPLE_BUCKET = 5 * 60
#: The infohash under which ``torrent_samples`` keeps the buckets in which an
#: instance was sampled.
EVERY_TORRENT = ""


@dataclass(frozen=True, slots=True)
class RollupPoint:
    """One hourly aggregate."""

    hour: int = 0
    scope_id: int = 0
    torrents: int = 0
    size: int = 0
    uploaded: int = 0
    downloaded: int = 0

    def as_json(self) -> dict[str, Any]:
        return {
            "t": self.hour,
            "scope_id": self.scope_id,
            "torrents": self.torrents,
            "size": self.size,
            "uploaded": self.uploaded,
            "downloaded": self.downloaded,
        }


@dataclass(slots=True)
class Stats:
    """The dashboard summary."""

    torrents: int = 0
    size_bytes: int = 0
    uploaded: int = 0
    downloaded: int = 0
    up_speed: int = 0
    dl_speed: int = 0
    by_group: dict[str, int] = field(default_factory=dict)
    by_risk: dict[str, int] = field(default_factory=dict)
    unregistered: int = 0
    stale: int = 0
    public_trackers: int = 0
    cross_seeded: int = 0
    instances: int = 0
    instances_up: int = 0
    trackers: int = 0
    revision: int = 0

    def as_json(self) -> dict[str, Any]:
        return {
            "torrents": self.torrents,
            "size_bytes": self.size_bytes,
            "uploaded": self.uploaded,
            "downloaded": self.downloaded,
            "up_speed": self.up_speed,
            "dl_speed": self.dl_speed,
            "by_group": self.by_group,
            "by_risk": self.by_risk,
            "unregistered": self.unregistered,
            "stale": self.stale,
            "public_trackers": self.public_trackers,
            "cross_seeded": self.cross_seeded,
            "instances": self.instances,
            "instances_up": self.instances_up,
            "trackers": self.trackers,
            "revision": self.revision,
        }


class HistoryQueries(StoreBase):
    """Mixed into :class:`tm.store.Store`."""

    # ── Samples ──────────────────────────────────────────────────────────

    async def write_samples(self, instance_id: int, torrents: Sequence[Reported]) -> None:
        """Record a history point per torrent, at bucket resolution.

        Only a point that differs from the torrent's last one is stored: most
        torrents transfer nothing most of the time, and each point is on a
        disk page of its own. The bucket itself is stored once for the
        instance, under :data:`EVERY_TORRENT`, which tells :meth:`samples` how
        far the last point of a torrent holds, and where nobody was looking.

        Writing the same bucket again replaces it.
        """
        if not torrents:
            return
        # Forgotten until it is stored, and read again if it was not: a
        # cancelled write may have been committed.
        last = self._sampled.pop(instance_id, None)
        if last is None:
            last = await self._last_samples(instance_id)
        points: dict[str, tuple[Any, ...]] = {
            t.hash: (t.uploaded, t.downloaded, t.ratio, t.up_speed) for t in torrents
        }
        bucket = (now() // SAMPLE_BUCKET) * SAMPLE_BUCKET
        # When the clock was put back, there are points after this one already.
        # Until time gets past them, none can be taken for a torrent's last.
        later = await self.fetch_value(
            "SELECT 1 FROM torrent_samples WHERE instance_id = ? AND infohash = ? AND bucket > ?",
            (instance_id, EVERY_TORRENT, bucket),
        )
        moved = [(h, *point) for h, point in points.items() if later or last.get(h) != point]
        async with self.transaction() as conn:
            await conn.executemany(
                """INSERT INTO torrent_samples
                       (instance_id, bucket, infohash, uploaded, downloaded, ratio, up_speed)
                   VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(instance_id, infohash, bucket) DO UPDATE SET
                       uploaded=excluded.uploaded, downloaded=excluded.downloaded,
                       ratio=excluded.ratio, up_speed=excluded.up_speed""",
                [(instance_id, bucket, *row) for row in [(EVERY_TORRENT, 0, 0, 0.0, 0), *moved]],
            )
        if not later:
            self._sampled[instance_id] = points

    async def _last_samples(self, instance_id: int) -> dict[str, tuple[Any, ...]]:
        """The last point stored of each torrent since it was added, for the
        first bucket after a start."""
        rows = await self.fetch_all(
            # CROSS: torrents first. Left to choose, SQLite reads the whole
            # history instead while it has no statistics on it.
            """SELECT s.infohash, s.uploaded, s.downloaded, s.ratio, s.up_speed
               FROM torrents t CROSS JOIN torrent_samples s
                   ON s.instance_id = t.instance_id AND s.infohash = t.infohash
                  AND s.bucket = (SELECT MAX(bucket) FROM torrent_samples
                                  WHERE instance_id = t.instance_id AND infohash = t.infohash)
                  AND s.bucket > t.first_seen_at - ?2
               WHERE t.instance_id = ?1""",
            (instance_id, SAMPLE_BUCKET),
        )
        return {row[0]: tuple(row[1:]) for row in rows}

    async def samples(self, ref: TorrentRef, since: int) -> list[Sample]:
        """A torrent's history within a window: a point for every bucket in
        which its instance was sampled, each being the last one stored. Of the
        time before it was last added, only the points stored."""
        rows = await self.fetch_all(
            """SELECT b.bucket, s.uploaded, s.downloaded, s.ratio, s.up_speed
               FROM (SELECT DISTINCT bucket FROM torrent_samples
                     WHERE instance_id = ?1 AND infohash IN (?2, ?3) AND bucket >= ?4) b
               JOIN torrent_samples s
                   ON s.instance_id = ?1 AND s.infohash = ?2
                  AND s.bucket = (SELECT MAX(bucket) FROM torrent_samples
                                  WHERE instance_id = ?1 AND infohash = ?2
                                    AND bucket <= b.bucket)
               WHERE s.bucket = b.bucket OR b.bucket >= (
                   SELECT first_seen_at FROM torrents
                   WHERE instance_id = ?1 AND infohash = ?2)
               ORDER BY b.bucket""",
            (ref.instance, ref.hash, EVERY_TORRENT, since),
        )
        return [
            Sample(bucket=row[0], uploaded=row[1], downloaded=row[2], ratio=row[3], up_speed=row[4])
            for row in rows
        ]

    async def recent_upload_rate(self, ref: TorrentRef, window_seconds: int) -> float:
        """Estimate bytes/second of upload from a torrent's samples.

        This is what the risk projection extrapolates from. It returns 0
        when there is not enough history to say anything, because assuming
        a torrent will make it is the optimistic error.
        """
        samples = await self.samples(ref, now() - window_seconds)
        if len(samples) < 2:
            return 0.0
        first, last = samples[0], samples[-1]
        if last.uploaded < first.uploaded:
            # Counters reset, e.g. after a recheck. Reading that as progress
            # would invent an enormous upload rate.
            return 0.0
        return (last.uploaded - first.uploaded) / (last.bucket - first.bucket)

    # ── Rollups ──────────────────────────────────────────────────────────

    async def write_rollups(self) -> None:
        """Fold current totals into the hourly rollup tables, and each
        torrent's counters into today's daily reading."""
        uploaded, downloaded = live_sql("uploaded"), live_sql("downloaded")
        hour = (now() // 3600) * 3600
        async with self.transaction() as conn:
            await conn.execute(
                f"""INSERT INTO torrent_daily (instance_id, infohash, day, uploaded, downloaded)
                   SELECT instance_id, infohash, ?, {uploaded}, {downloaded} FROM torrents t WHERE 1
                   ON CONFLICT(instance_id, infohash, day) DO UPDATE SET
                       uploaded=excluded.uploaded, downloaded=excluded.downloaded
                   WHERE uploaded != excluded.uploaded OR downloaded != excluded.downloaded""",
                ((hour // 86400) * 86400,),
            )
            for scope, column in (("instance", "instance_id"), ("tracker", "tracker_id")):
                # The scope and column are from this fixed tuple, never from
                # a caller, which is why interpolating them is safe here.
                await conn.execute(
                    f"""INSERT INTO rollup_hourly
                            (scope, scope_id, hour, torrents, size, uploaded, downloaded)
                        SELECT '{scope}', {column}, ?, COUNT(*), COALESCE(SUM(size),0),
                               COALESCE(SUM({uploaded}),0), COALESCE(SUM({downloaded}),0)
                        FROM torrents t WHERE {column} IS NOT NULL GROUP BY {column}
                        ON CONFLICT(scope, scope_id, hour) DO UPDATE SET
                            torrents=excluded.torrents, size=excluded.size,
                            uploaded=excluded.uploaded, downloaded=excluded.downloaded""",
                    (hour,),
                )

    async def rollups(self, scope: str, since: int) -> list[RollupPoint]:
        rows = await self.fetch_all(
            """SELECT hour, scope_id, torrents, size, uploaded, downloaded FROM rollup_hourly
               WHERE scope = ? AND hour >= ? ORDER BY hour""",
            (scope, since),
        )
        return [RollupPoint(*row) for row in rows]

    async def hourly_totals(self, scope: str, since: int) -> list[RollupPoint]:
        """Aggregate a scope's rollups across every id.

        The ``uploaded`` figure is cumulative, because that is what the
        instances report. Callers that want "uploaded during this hour"
        difference consecutive points and clamp negatives: a recheck, a
        removal or a statistics reset makes the counter go down, and
        reading that as a wraparound would invent an enormous spike.
        """
        rows = await self.fetch_all(
            """SELECT hour, 0, SUM(torrents), SUM(size), SUM(uploaded), SUM(downloaded)
               FROM rollup_hourly WHERE scope = ? AND hour >= ?
               GROUP BY hour ORDER BY hour""",
            (scope, since),
        )
        return [RollupPoint(*row) for row in rows]

    async def write_rollup_at(self, scope: str, scope_id: int, hour: int, p: RollupPoint) -> None:
        """Write one hourly rollup point directly.

        :meth:`write_rollups` folds the *current* totals, which is all the
        maintenance loop needs; this exists for backfill — importing
        history, or ``tm demo seed`` giving the charts something to draw.
        """
        await self.execute(
            """INSERT INTO rollup_hourly
                   (scope, scope_id, hour, torrents, size, uploaded, downloaded)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(scope, scope_id, hour) DO UPDATE SET
                   torrents=excluded.torrents, size=excluded.size,
                   uploaded=excluded.uploaded, downloaded=excluded.downloaded""",
            (scope, scope_id, hour, p.torrents, p.size, p.uploaded, p.downloaded),
        )

    # ── Stats ────────────────────────────────────────────────────────────

    async def stats(self) -> Stats:
        """The dashboard numbers, one pass per dimension."""
        out = Stats(revision=self.revision)

        row = await self.fetch_one(
            f"""SELECT COUNT(*), COALESCE(SUM(size),0),
                      COALESCE(SUM({live_sql("uploaded")}),0),
                      COALESCE(SUM({live_sql("downloaded")}),0),
                      COALESCE(SUM({live_sql("up_speed")}),0),
                      COALESCE(SUM({live_sql("dl_speed")}),0),
                      COALESCE(SUM(CASE WHEN unregistered THEN 1 ELSE 0 END),0),
                      COALESCE(SUM(CASE WHEN stale THEN 1 ELSE 0 END),0),
                      COALESCE(SUM(CASE WHEN public_trackers THEN 1 ELSE 0 END),0)
               FROM torrents t"""
        )
        if row is not None:
            (
                out.torrents,
                _,
                out.uploaded,
                out.downloaded,
                out.up_speed,
                out.dl_speed,
                out.unregistered,
                out.stale,
                out.public_trackers,
            ) = row
        out.size_bytes = await self.disk_bytes()

        for column, target in (("state_group", out.by_group), ("risk", out.by_risk)):
            for key, count in await self.fetch_all(
                f"SELECT {column}, COUNT(*) FROM torrents GROUP BY {column}"
            ):
                target[key] = count

        out.cross_seeded = int(
            await self.fetch_value(
                "SELECT COUNT(*) FROM "
                "(SELECT infohash FROM torrents GROUP BY infohash HAVING COUNT(*) > 1)",
                default=0,
            )
        )
        row = await self.fetch_one(
            "SELECT COUNT(*), COALESCE(SUM(CASE WHEN state = 'ok' THEN 1 ELSE 0 END),0) "
            "FROM instances"
        )
        if row is not None:
            out.instances, out.instances_up = row
        out.trackers = int(await self.fetch_value("SELECT COUNT(*) FROM trackers", default=0))
        return out

    async def disk_bytes(self) -> int:
        """What the torrents occupy on disk, each content counted once.

        Cross-seeds of one file are hardlinks to the same data, so summing
        torrent sizes counts it once per tracker. Torrents the content scan
        has not keyed yet still count, each on its own, until it has.
        """
        value = await self.fetch_value(
            """SELECT COALESCE(SUM(size), 0) FROM (
                   SELECT MAX(t.size) AS size
                   FROM torrents t
                   LEFT JOIN torrent_content ct ON ct.infohash = t.infohash
                   GROUP BY CASE WHEN COALESCE(ct.layout_key, '') = ''
                                 THEN t.infohash ELSE ct.layout_key END)"""
        )
        return int(value or 0)

    async def database_size(self) -> int:
        """The database file size in bytes, for metrics and doctor."""
        pages = int(await self.fetch_value("PRAGMA page_count", default=0))
        page_size = int(await self.fetch_value("PRAGMA page_size", default=0))
        return pages * page_size

    # ── Retention ────────────────────────────────────────────────────────

    async def prune(
        self, retain_samples: int, retain_rollups: int, retain_audit: int
    ) -> dict[str, int]:
        """Apply the retention windows and reclaim space.

        Returns rows removed per table, for metrics and the log line.
        """
        out: dict[str, int] = {}
        current = now()
        for table, expired, cutoff in (
            # All but the last point before the window: it holds until the next.
            (
                "torrent_samples",
                """bucket < ?1 AND bucket < (
                       SELECT MAX(bucket) FROM torrent_samples later
                       WHERE later.instance_id = torrent_samples.instance_id
                         AND later.infohash = torrent_samples.infohash
                         AND later.bucket <= ?1)""",
                current - retain_samples,
            ),
            ("rollup_hourly", "hour < ?1", current - retain_rollups),
            ("torrent_daily", "day < ?1", current - retain_rollups),
            ("audit_log", "at < ?1", current - retain_audit),
            ("sessions", "expires_at < ?1", current),
        ):
            try:
                out[table] = await self.execute(f"DELETE FROM {table} WHERE {expired}", (cutoff,))
            except Exception as err:
                raise StoreError(f"pruning {table}: {err}") from err

        # Content identities whose torrent is no longer mirrored anywhere.
        # There is no foreign key on purpose — the identity is a property of
        # the infohash and outlives any one instance holding it — so this is
        # where the orphans go.
        out["torrent_content"] = await self.prune_orphan_content()
        out["content_drafts"] = await self.prune_orphan_drafts()

        out["torrent_daily"] += await self.execute(
            """DELETE FROM torrent_daily WHERE NOT EXISTS (
                   SELECT 1 FROM torrents t
                   WHERE t.instance_id = torrent_daily.instance_id
                     AND t.infohash = torrent_daily.infohash)
               AND day < ?""",
            (current - retain_audit,),
        )

        # Samples whose torrent is long gone: kept only while the audit
        # window can still explain what happened to it.
        out["torrent_samples"] += await self.execute(
            """DELETE FROM torrent_samples WHERE NOT EXISTS (
                   SELECT 1 FROM torrents t
                   WHERE t.instance_id = torrent_samples.instance_id
                     AND t.infohash = torrent_samples.infohash)
               AND bucket < ? AND infohash != ?""",
            (current - retain_audit, EVERY_TORRENT),
        )

        for pragma in ("PRAGMA incremental_vacuum", "PRAGMA optimize"):
            await self.run_pragma(pragma)
        return out
