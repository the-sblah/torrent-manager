"""Samples, hourly rollups, the dashboard summary and retention."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from tm.models import Sample, Torrent, TorrentRef
from tm.store.base import StoreBase, StoreError, now
from tm.store.deferred import live_sql

__all__ = ["SAMPLE_BUCKET", "HistoryQueries", "RollupPoint", "Stats"]

#: The history resolution. Five minutes is fine enough to give a 72-hour
#: seeding window a believable slope, which is what the risk projection
#: needs, and coarse enough that a 3-second poll costs one row per torrent
#: per bucket rather than one per poll.
SAMPLE_BUCKET = 5 * 60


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

    async def write_samples(self, instance_id: int, torrents: list[Torrent]) -> None:
        """Record a history point per torrent, at bucket resolution.

        Re-writing the same bucket replaces it, so a poll every 3s costs one
        row per torrent per five minutes rather than one per poll.
        """
        if not torrents:
            return
        bucket = (now() // SAMPLE_BUCKET) * SAMPLE_BUCKET
        await self.execute_many(
            """INSERT INTO torrent_samples
                   (instance_id, infohash, bucket, uploaded, downloaded, ratio, up_speed)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(instance_id, infohash, bucket) DO UPDATE SET
                   uploaded=excluded.uploaded, downloaded=excluded.downloaded,
                   ratio=excluded.ratio, up_speed=excluded.up_speed""",
            [
                (instance_id, t.hash, bucket, t.uploaded, t.downloaded, t.ratio, t.up_speed)
                for t in torrents
            ],
        )

    async def samples(self, ref: TorrentRef, since: int) -> list[Sample]:
        """A torrent's history within a window."""
        rows = await self.fetch_all(
            """SELECT bucket, uploaded, downloaded, ratio, up_speed FROM torrent_samples
               WHERE instance_id = ? AND infohash = ? AND bucket >= ?
               ORDER BY bucket""",
            (ref.instance, ref.hash, since),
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
        since = now() - window_seconds
        row = await self.fetch_one(
            """SELECT COUNT(*), COALESCE(MIN(bucket),0), COALESCE(MAX(bucket),0)
               FROM torrent_samples WHERE instance_id = ? AND infohash = ? AND bucket >= ?""",
            (ref.instance, ref.hash, since),
        )
        if row is None:
            return 0.0
        count, first_bucket, last_bucket = row[0], row[1], row[2]
        if count < 2 or last_bucket <= first_bucket:
            return 0.0

        first = await self.fetch_value(
            "SELECT uploaded FROM torrent_samples WHERE instance_id=? AND infohash=? AND bucket=?",
            (ref.instance, ref.hash, first_bucket),
            default=0,
        )
        last = await self.fetch_value(
            "SELECT uploaded FROM torrent_samples WHERE instance_id=? AND infohash=? AND bucket=?",
            (ref.instance, ref.hash, last_bucket),
            default=0,
        )
        if last < first:
            # Counters reset, e.g. after a recheck. Reading that as progress
            # would invent an enormous upload rate.
            return 0.0
        return (last - first) / (last_bucket - first_bucket)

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
                       uploaded=excluded.uploaded, downloaded=excluded.downloaded""",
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
        for table, column, cutoff in (
            ("torrent_samples", "bucket", current - retain_samples),
            ("rollup_hourly", "hour", current - retain_rollups),
            ("torrent_daily", "day", current - retain_rollups),
            ("audit_log", "at", current - retain_audit),
            ("sessions", "expires_at", current),
        ):
            try:
                out[table] = await self.execute(
                    f"DELETE FROM {table} WHERE {column} < ?", (cutoff,)
                )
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
               AND bucket < ?""",
            (current - retain_audit,),
        )

        for pragma in ("PRAGMA incremental_vacuum", "PRAGMA optimize"):
            await self.run_pragma(pragma)
        return out
