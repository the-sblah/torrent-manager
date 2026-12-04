"""Tracker health: what each tracker's site and announce hosts answered.
See :mod:`tm.health`."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

from tm.models import HealthBucket, HealthTarget, TrackerHealth
from tm.store.base import StoreBase

__all__ = ["HealthQueries", "Probe", "origin"]

HOUR = 3600
DAY = 86400
#: How far back the hourly strip goes.
STRIP_HOURS = 7 * 24

#: (tracker id, kind, target, at, ok, status, ms, error)
Probe = tuple[int, str, str, int, bool, int, int, str]


def origin(url: str) -> str:
    """``scheme://host[:port]`` of an http(s) URL, or '' for anything else.
    The path and query are dropped: an announce URL carries the passkey."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return ""
    default = 443 if parts.scheme == "https" else 80
    host = parts.hostname.lower()
    return f"{parts.scheme}://{host}" + (f":{port}" if port and port != default else "")


class HealthQueries(StoreBase):
    """Mixed into :class:`tm.store.Store`."""

    async def health_targets(self) -> list[tuple[int, str, str]]:
        """What to probe: each tracker's site, and the announce hosts its
        torrents use, as ``(tracker id, kind, origin)``. A host that is also
        the site is probed once, as the site."""
        out: dict[tuple[int, str], str] = {}
        for tracker_id, site_url in await self.fetch_all(
            "SELECT id, site_url FROM trackers WHERE site_url != ''"
        ):
            target = origin(site_url)
            if target:
                out[(tracker_id, target)] = "site"
        rows = await self.fetch_all(
            """SELECT DISTINCT h.tracker_id, tt.url
               FROM torrent_trackers tt
               JOIN tracker_hosts h ON h.host = tt.host"""
        )
        for tracker_id, url in rows:
            target = origin(url)
            if target:
                out.setdefault((tracker_id, target), "announce")
        return sorted((tid, kind, target) for (tid, target), kind in out.items())

    async def record_probes(self, probes: Iterable[Probe], *, before: int) -> None:
        """Store a round of probes, and drop those older than ``before``."""
        await self.execute_many(
            """INSERT INTO tracker_probes (tracker_id, kind, target, at, ok, status, ms, error)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            [(t, k, g, at, int(ok), st, ms, err[:300]) for t, k, g, at, ok, st, ms, err in probes],
        )
        await self.execute("DELETE FROM tracker_probes WHERE at < ?", (before,))
        self.bump_revision()

    async def tracker_health(self, now: int) -> list[TrackerHealth]:
        """Every tracker probed in the last week, its targets, their uptime
        over 24 hours, 7 and 30 days, and an hourly strip of the week."""
        week = now - STRIP_HOURS * HOUR
        uptimes = await self.fetch_all(
            """SELECT tracker_id, target, kind,
                      SUM(CASE WHEN at >= ?1 THEN 1 ELSE 0 END),
                      SUM(CASE WHEN at >= ?1 THEN ok ELSE 0 END),
                      SUM(CASE WHEN at >= ?2 THEN 1 ELSE 0 END),
                      SUM(CASE WHEN at >= ?2 THEN ok ELSE 0 END),
                      COUNT(*), SUM(ok), MAX(at)
               FROM tracker_probes WHERE at >= ?3
               GROUP BY tracker_id, target
               HAVING MAX(at) >= ?2""",
            (now - DAY, week, now - 30 * DAY),
        )
        if not uptimes:
            return []
        last = {
            (row[0], row[1]): row[2:]
            for row in await self.fetch_all(
                """SELECT p.tracker_id, p.target, p.ok, p.at, p.status, p.ms, p.error
                   FROM tracker_probes p
                   JOIN (SELECT tracker_id, target, MAX(at) AS at FROM tracker_probes
                         WHERE at >= ? GROUP BY tracker_id, target) m
                     ON m.tracker_id = p.tracker_id AND m.target = p.target AND m.at = p.at""",
                (week,),
            )
        }
        hours: dict[tuple[int, str], dict[int, HealthBucket]] = {}
        for tracker_id, target, hour, probes, ok, ms in await self.fetch_all(
            """SELECT tracker_id, target, at / 3600 * 3600, COUNT(*), SUM(ok),
                      COALESCE(AVG(CASE WHEN status > 0 THEN ms END), 0)
               FROM tracker_probes WHERE at >= ?
               GROUP BY tracker_id, target, at / 3600""",
            (week,),
        ):
            hours.setdefault((tracker_id, target), {})[hour] = HealthBucket(
                start=hour, probes=probes, ok=ok, ms=int(ms)
            )
        trackers = {
            row[0]: TrackerHealth(slug=row[1], name=row[2], retired=bool(row[3]))
            for row in await self.fetch_all("SELECT id, slug, name, retired FROM trackers")
        }
        first_hour = (now // HOUR) * HOUR - (STRIP_HOURS - 1) * HOUR
        for row in uptimes:
            tracker_id, target, kind = row[0], row[1], row[2]
            health = trackers.get(tracker_id)
            if health is None:
                continue
            ok, at, status, ms, error = last.get((tracker_id, target), (0, 0, 0, 0, ""))
            strip = hours.get((tracker_id, target), {})
            health.targets.append(
                HealthTarget(
                    kind=kind,
                    target=target,
                    up=bool(ok),
                    last_at=at,
                    last_status=status,
                    last_ms=ms,
                    last_error=error,
                    uptime_24h=_share(row[4], row[3]),
                    uptime_7d=_share(row[6], row[5]),
                    uptime_30d=_share(row[8], row[7]),
                    hours=[
                        strip.get(h, HealthBucket(start=h))
                        for h in range(first_hour, first_hour + STRIP_HOURS * HOUR, HOUR)
                    ],
                )
            )
        out = [h for h in trackers.values() if h.targets]
        for h in out:
            h.targets.sort(key=lambda t: (t.kind != "site", t.target))
        return sorted(out, key=lambda h: (h.retired, h.name.lower()))


def _share(ok: Any, total: Any) -> float | None:
    return round(ok / total, 4) if total else None
