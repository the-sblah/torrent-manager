"""Trackers, their policies, their taxonomy, and torrent attribution."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Any

import aiosqlite

from tm.models import Category, Policy, Torrent, TorrentRef, TorrentTracker, Tracker
from tm.store.base import (
    NotFoundError,
    StoreBase,
    StoreError,
    now,
    placeholders,
    split_tags,
)
from tm.store.filter import NOT_ANNOUNCED
from tm.store.hosts import is_unregistered, normalise_host, registrable_domain
from tm.store.torrents import TORRENT_SELECT, scan_torrent

__all__ = [
    "CategoryUsage",
    "Coverage",
    "RiskUpdate",
    "TagUsage",
    "TrackerQueries",
    "UnattributedHost",
]

TRACKER_SELECT = """
    SELECT k.id, k.slug, k.name, k.site_url, k.prowlarr_id, k.prowlarr_synced,
           p.min_seed_time_s, p.min_ratio, p.hnr_window_s, p.target_ratio,
           p.max_active, COALESCE(p.require_both,0), COALESCE(p.notes,''), k.failing_since,
           k.retired
    FROM trackers k
    LEFT JOIN tracker_policies p ON p.tracker_id = k.id"""

#: qBittorrent's tracker status enum: 2 means "working".
STATUS_WORKING = 2

#: How many torrents one transaction rewrites, so that a restarted
#: qBittorrent does not hold the write lock for its whole list.
WRITE_BATCH = 200


@dataclass(frozen=True, slots=True)
class UnattributedHost:
    """An announce host with no tracker, and how many torrents wait on it."""

    host: str
    torrents: int


@dataclass(frozen=True, slots=True)
class TagUsage:
    tag: str
    torrents: int


@dataclass(frozen=True, slots=True)
class CategoryUsage:
    """One qBittorrent category a tracker's torrents sit in, with the tags
    in use within it."""

    category: str
    torrents: int
    size_bytes: int
    tags: list[TagUsage]

    def as_json(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "torrents": self.torrents,
            "size_bytes": self.size_bytes,
            "tags": [{"tag": t.tag, "torrents": t.torrents} for t in self.tags],
        }


@dataclass(slots=True)
class TrackerCoverage:
    """How much of the scanned content one tracker carries."""

    slug: str
    name: str
    contents: int = 0
    size: int = 0
    #: Contents no other tracker carries.
    only_here: int = 0
    only_here_size: int = 0

    def as_json(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "name": self.name,
            "contents": self.contents,
            "size": self.size,
            "only_here": self.only_here,
            "only_here_size": self.only_here_size,
        }


@dataclass(slots=True)
class Coverage:
    """The library as distinct contents, and which trackers carry each."""

    contents: int = 0
    size: int = 0
    #: Contents on no known tracker.
    untracked: int = 0
    #: Torrents the content scan has not keyed yet, left out of every figure.
    unscanned: int = 0
    trackers: list[TrackerCoverage] = field(default_factory=list)
    #: overlap[a][b]: contents carried by both a and b, by slug.
    overlap: dict[str, dict[str, int]] = field(default_factory=dict)
    #: How many contents are carried by exactly n trackers, by n.
    spread: dict[int, int] = field(default_factory=dict)

    def as_json(self) -> dict[str, Any]:
        return {
            "contents": self.contents,
            "size": self.size,
            "untracked": self.untracked,
            "unscanned": self.unscanned,
            "trackers": [t.as_json() for t in self.trackers],
            "overlap": self.overlap,
            "spread": {str(n): count for n, count in sorted(self.spread.items())},
        }


@dataclass(slots=True)
class IdleContent:
    """A content that uploaded next to nothing over the window."""

    content_key: str
    name: str
    size: int
    uploaded: int
    torrents: int
    trackers: list[str]
    #: Some torrent of it still owes its tracker seeding.
    obligation: bool
    #: Every torrent carrying it, so the UI can act on the content.
    refs: list[TorrentRef] = field(default_factory=list)

    def as_json(self) -> dict[str, Any]:
        return {
            "content_key": self.content_key,
            "name": self.name,
            "size": self.size,
            "uploaded": self.uploaded,
            "torrents": self.torrents,
            "trackers": self.trackers,
            "obligation": self.obligation,
            "refs": [r.model_dump() for r in self.refs],
        }


@dataclass(frozen=True, slots=True)
class RiskUpdate:
    """One computed risk verdict."""

    ref: TorrentRef
    risk: str
    reason: str


def scan_tracker(row: sqlite3.Row) -> Tracker:
    tracker = Tracker(
        id=row[0],
        slug=row[1],
        name=row[2],
        site_url=row[3] or "",
        prowlarr_id=row[4] or 0,
        prowlarr_synced=bool(row[5]),
        failing_since=row[13] or 0,
        retired=bool(row[14]),
    )
    tracker.policy = Policy(
        min_seed_time=row[6],
        min_ratio=row[7],
        hnr_window=row[8],
        target_ratio=row[9],
        max_active=row[10],
        require_both=bool(row[11]),
        notes=row[12] or "",
    )
    return tracker


class TrackerQueries(StoreBase):
    """Mixed into :class:`tm.store.Store`."""

    # ── Trackers ─────────────────────────────────────────────────────────

    async def list_trackers(self) -> list[Tracker]:
        """Every tracker with its policy and aggregates."""
        # By name as a reader sorts them: "alpha" before "Zeta".
        rows = await self.fetch_all(TRACKER_SELECT + " ORDER BY k.name COLLATE NOCASE, k.slug")
        trackers = [scan_tracker(row) for row in rows]
        await self._attach_tracker_hosts(trackers)
        await self._attach_tracker_totals(trackers)
        return trackers

    async def get_tracker(self, slug: str) -> Tracker:
        row = await self.fetch_one(TRACKER_SELECT + " WHERE k.slug = ?", (slug,))
        if row is None:
            raise NotFoundError(f"no tracker {slug!r}")
        trackers = [scan_tracker(row)]
        await self._attach_tracker_hosts(trackers)
        await self._attach_tracker_totals(trackers)
        return trackers[0]

    async def _attach_tracker_hosts(self, trackers: list[Tracker]) -> None:
        if not trackers:
            return
        rows = await self.fetch_all("SELECT tracker_id, host FROM tracker_hosts ORDER BY host")
        hosts: dict[int, list[str]] = {}
        for row in rows:
            hosts.setdefault(row[0], []).append(row[1])
        for tracker in trackers:
            tracker.hosts = hosts.get(tracker.id, [])

    async def _attach_tracker_totals(self, trackers: list[Tracker]) -> None:
        if not trackers:
            return
        rows = await self.fetch_all(
            f"""SELECT tracker_id, COUNT(*), COALESCE(SUM(size),0), COALESCE(SUM(uploaded),0),
                      COALESCE(SUM(CASE WHEN risk = 'at_risk'  THEN 1 ELSE 0 END),0),
                      COALESCE(SUM(CASE WHEN risk = 'breached' THEN 1 ELSE 0 END),0),
                      COALESCE(SUM({NOT_ANNOUNCED}),0)
               FROM torrents t WHERE tracker_id IS NOT NULL GROUP BY tracker_id"""
        )
        totals = {row[0]: row[1:] for row in rows}
        for tracker in trackers:
            if tracker.id in totals:
                count, size, uploaded, at_risk, breached, silent = totals[tracker.id]
                tracker.torrents, tracker.size_bytes, tracker.uploaded = count, size, uploaded
                tracker.at_risk, tracker.breached = at_risk, breached
                tracker.not_announced = silent
        answers = {
            row[0]: (int(row[1]), int(row[2]))
            for row in await self.fetch_all(
                """SELECT tracker_id, SUM(state = 'allowed'), SUM(state = 'ignored')
                   FROM tracker_subcategories GROUP BY tracker_id"""
            )
        }
        accounts = await self.tracker_accounts()
        readings = await self.latest_site_stats()
        for tracker in trackers:
            tracker.allowed_subcategories, tracker.ignored_subcategories = answers.get(
                tracker.id, (0, 0)
            )
            tracker.account = accounts.get(tracker.id)
            tracker.site_stats = readings.get(tracker.id)
            if tracker.site_stats is not None:
                tracker.ratio_estimate = await self.ratio_estimate(tracker.id, tracker.site_stats)

    async def upsert_tracker(self, tracker: Tracker) -> int:
        """Create or update a tracker by slug and return its id.

        Prowlarr sync and manual creation share this path.
        """
        await self.execute(
            """INSERT INTO trackers (slug, name, site_url, prowlarr_id, prowlarr_synced, created_at)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(slug) DO UPDATE SET name=excluded.name, site_url=excluded.site_url,
                   prowlarr_id=excluded.prowlarr_id, prowlarr_synced=excluded.prowlarr_synced""",
            (
                tracker.slug,
                tracker.name,
                tracker.site_url,
                tracker.prowlarr_id,
                tracker.prowlarr_synced,
                now(),
            ),
        )
        tracker_id = int(
            await self.fetch_value("SELECT id FROM trackers WHERE slug = ?", (tracker.slug,))
        )
        self.bump_revision()
        return tracker_id

    async def prowlarr_slugs(self) -> dict[int, str]:
        """The slug each Prowlarr indexer is already stored under."""
        rows = await self.fetch_all("SELECT prowlarr_id, slug FROM trackers WHERE prowlarr_id > 0")
        return {int(prowlarr_id): slug for prowlarr_id, slug in rows}

    async def set_tracker_retired(self, tracker_id: int, retired: bool) -> None:
        await self.execute(
            "UPDATE trackers SET retired = ? WHERE id = ?", (int(retired), tracker_id)
        )
        self.bump_revision()

    async def delete_tracker(self, slug: str) -> None:
        """Remove a tracker.

        Torrents keep existing with a NULL attribution (ON DELETE SET NULL):
        losing the tracker must not lose the torrent.
        """
        if await self.execute("DELETE FROM trackers WHERE slug = ?", (slug,)) == 0:
            raise NotFoundError(f"no tracker {slug!r}")
        self.bump_revision()

    async def set_policy(self, tracker_id: int, policy: Policy) -> None:
        """Replace a tracker's policy."""
        await self.execute(
            """INSERT INTO tracker_policies (tracker_id, min_seed_time_s, min_ratio,
                   hnr_window_s, target_ratio, max_active, require_both, notes)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(tracker_id) DO UPDATE SET
                   min_seed_time_s=excluded.min_seed_time_s, min_ratio=excluded.min_ratio,
                   hnr_window_s=excluded.hnr_window_s, target_ratio=excluded.target_ratio,
                   max_active=excluded.max_active, require_both=excluded.require_both,
                   notes=excluded.notes""",
            (
                tracker_id,
                policy.min_seed_time,
                policy.min_ratio,
                policy.hnr_window,
                policy.target_ratio,
                policy.max_active,
                policy.require_both,
                policy.notes,
            ),
        )
        self.bump_revision()

    # ── Hosts ────────────────────────────────────────────────────────────

    async def set_trackers_failing_since(self, by_prowlarr_id: dict[int, int]) -> None:
        """Record Prowlarr's view of indexer health on every synced tracker:
        the first-failure epoch for those failing, 0 for the rest."""
        async with self.transaction() as conn:
            await conn.execute(
                "UPDATE trackers SET failing_since = 0 WHERE prowlarr_id > 0 AND failing_since <> 0"
            )
            await conn.executemany(
                "UPDATE trackers SET failing_since = ? WHERE prowlarr_id = ?",
                [(since, prowlarr_id) for prowlarr_id, since in by_prowlarr_id.items()],
            )
        self.bump_revision()

    async def coverage(self) -> Coverage:
        """Count the library by content rather than by torrent.

        One file on disk is often seeded by several torrents, one per
        tracker; the content key is what says they are the same thing, so
        a content is counted once however many torrents carry it.
        """
        rows = await self.fetch_all(
            """SELECT COALESCE(ct.layout_key,''), COALESCE(k.slug,''), COALESCE(k.name,''), t.size
               FROM torrents t
               LEFT JOIN torrent_content ct ON ct.infohash = t.infohash
               LEFT JOIN trackers k ON k.id = t.tracker_id"""
        )
        out = Coverage()
        carriers: dict[str, set[str]] = {}
        sizes: dict[str, int] = {}
        names: dict[str, str] = {}
        for key, slug, name, size in rows:
            if not key:
                out.unscanned += 1
                continue
            sizes[key] = max(sizes.get(key, 0), size)
            held = carriers.setdefault(key, set())
            if slug:
                held.add(slug)
                names[slug] = name or slug

        by_slug = {slug: TrackerCoverage(slug=slug, name=name) for slug, name in names.items()}
        out.overlap = {a: dict.fromkeys(names, 0) for a in names}
        for key, held in carriers.items():
            out.contents += 1
            out.size += sizes[key]
            out.spread[len(held)] = out.spread.get(len(held), 0) + 1
            if not held:
                out.untracked += 1
            for slug in held:
                entry = by_slug[slug]
                entry.contents += 1
                entry.size += sizes[key]
                if len(held) == 1:
                    entry.only_here += 1
                    entry.only_here_size += sizes[key]
                for other in held:
                    out.overlap[slug][other] += 1
        out.trackers = sorted(by_slug.values(), key=lambda t: (-t.contents, t.name.lower()))
        return out

    async def idle_contents(
        self, window: int, threshold: float = 0.01
    ) -> tuple[list[IdleContent], int, int]:
        """Contents held for longer than the window that uploaded less than
        ``threshold`` of their size during it, largest first; with how many
        contents were measured and their total size.

        Upload is the growth of each torrent's counter across its daily
        readings in the window, summed over every torrent of the content: a file seeded
        through four trackers earns through all four.
        """
        since = now() - window
        grown = {
            (row[0], row[1]): row[2]
            for row in await self.fetch_all(
                """SELECT instance_id, infohash, MAX(uploaded) - MIN(uploaded)
                   FROM torrent_daily WHERE day >= ?
                   GROUP BY instance_id, infohash""",
                ((since // 86400) * 86400,),
            )
        }
        rows = await self.fetch_all(
            """SELECT t.instance_id, t.infohash, COALESCE(ct.layout_key, ''), t.name, t.size,
                      t.added_on, t.risk, COALESCE(k.name, '')
               FROM torrents t
               LEFT JOIN torrent_content ct ON ct.infohash = t.infohash
               LEFT JOIN trackers k ON k.id = t.tracker_id"""
        )
        groups: dict[str, IdleContent] = {}
        oldest: dict[str, int] = {}
        for instance_id, infohash, key, name, size, added_on, risk, tracker in rows:
            group_key = key or f"{instance_id}:{infohash}"
            entry = groups.get(group_key)
            if entry is None:
                entry = groups[group_key] = IdleContent(
                    content_key=key,
                    name=name,
                    size=0,
                    uploaded=0,
                    torrents=0,
                    trackers=[],
                    obligation=False,
                )
                oldest[group_key] = added_on
            entry.size = max(entry.size, size)
            entry.uploaded += grown.get((instance_id, infohash), 0)
            entry.torrents += 1
            entry.refs.append(TorrentRef(instance=instance_id, hash=infohash))
            if tracker and tracker not in entry.trackers:
                entry.trackers.append(tracker)
            entry.obligation = entry.obligation or risk not in ("", "none")
            oldest[group_key] = min(oldest[group_key], added_on)

        idle = [
            g
            for key, g in groups.items()
            if g.size > 0 and g.uploaded < threshold * g.size and oldest[key] <= since
        ]
        idle.sort(key=lambda g: -g.size)
        return idle, len(groups), sum(g.size for g in groups.values())

    async def daily_history_since(self) -> int:
        """The first day with a daily reading, or 0 when there is none."""
        return int(await self.fetch_value("SELECT COALESCE(MIN(day), 0) FROM torrent_daily") or 0)

    async def add_tracker_host(self, tracker_id: int, host: str) -> None:
        """Bind an announce host to a tracker.

        A host belongs to exactly one tracker, so this reassigns rather than
        duplicating, and re-attributes the torrents already announcing there
        — which is what makes one click in settings resolve a whole backlog.
        """
        host = normalise_host(host)
        if not host:
            raise StoreError("empty host")
        async with self.transaction() as conn:
            await conn.execute(
                """INSERT INTO tracker_hosts (host, tracker_id) VALUES (?,?)
                   ON CONFLICT(host) DO UPDATE SET tracker_id=excluded.tracker_id""",
                (host, tracker_id),
            )
            await conn.execute(
                """UPDATE torrents SET tracker_id = ?
                   WHERE (instance_id, infohash) IN (
                       SELECT instance_id, infohash FROM torrent_trackers WHERE host = ?)""",
                (tracker_id, host),
            )
        self.bump_revision()

    async def remove_tracker_host(self, host: str) -> None:
        await self.execute("DELETE FROM tracker_hosts WHERE host = ?", (normalise_host(host),))

    async def unattributed_hosts(self) -> list[UnattributedHost]:
        """Powers the "assign to a tracker?" prompt in settings."""
        rows = await self.fetch_all(
            """SELECT tt.host, COUNT(DISTINCT tt.instance_id || ':' || tt.infohash) AS n
               FROM torrent_trackers tt
               LEFT JOIN tracker_hosts th ON th.host = tt.host
               WHERE th.host IS NULL AND tt.host != ''
               GROUP BY tt.host ORDER BY n DESC"""
        )
        return [UnattributedHost(host=row[0], torrents=row[1]) for row in rows]

    # ── Categories ───────────────────────────────────────────────────────

    async def replace_categories(self, tracker_id: int, categories: list[Category]) -> None:
        """Swap a tracker's taxonomy wholesale, as Prowlarr sync does."""
        # An indexer's category tree may list the same id twice — a
        # subcategory reachable under two parents, or a tracker-native id
        # that collides with a normalised one. The first occurrence wins,
        # which is the shallowest and most general name. Without this the
        # sync fails on a UNIQUE constraint and the whole tracker goes
        # unsynced.
        seen: set[int] = set()
        rows = []
        for category in categories:
            if category.id in seen:
                continue
            seen.add(category.id)
            rows.append((tracker_id, category.id, category.newznab, category.name, category.parent))

        async with self.transaction() as conn:
            await conn.execute("DELETE FROM tracker_categories WHERE tracker_id = ?", (tracker_id,))
            if rows:
                await conn.executemany(
                    """INSERT INTO tracker_categories
                           (tracker_id, cat_id, newznab_id, name, parent_id)
                       VALUES (?,?,?,?,?)
                       ON CONFLICT(tracker_id, cat_id) DO NOTHING""",
                    rows,
                )

    async def categories(self, tracker_id: int) -> list[Category]:
        """A tracker's taxonomy."""
        rows = await self.fetch_all(
            """SELECT cat_id, newznab_id, name, parent_id FROM tracker_categories
               WHERE tracker_id = ? ORDER BY cat_id""",
            (tracker_id,),
        )
        return [
            Category(id=row[0], newznab=row[1] or 0, name=row[2], parent=row[3] or 0)
            for row in rows
        ]

    # ── Attribution ──────────────────────────────────────────────────────

    async def set_torrent_trackers(self, ref: TorrentRef, announces: list[TorrentTracker]) -> None:
        """Replace a torrent's announce list and re-run attribution.

        The primary attribution is the first announce with a working
        status: that is the tracker whose rules actually bind you.
        """
        async with self.transaction() as conn:
            await self._write_announces(conn, ref, announces)
        self.bump_revision()

    async def set_instance_trackers(
        self, instance_id: int, announces: dict[str, list[TorrentTracker]], *, force: bool = False
    ) -> int:
        """Store the announce lists of a whole instance, rewriting only the
        torrents whose list changed, or all of them with *force*. Returns how
        many were rewritten."""
        stored: dict[str, dict[str, tuple[int, str]]] = {
            row[0]: {}
            for row in await self.fetch_all(
                "SELECT infohash FROM torrents WHERE instance_id = ?", (instance_id,)
            )
        }
        for torrent_hash, url, status, msg in await self.fetch_all(
            "SELECT infohash, url, status, msg FROM torrent_trackers WHERE instance_id = ?",
            (instance_id,),
        ):
            stored.setdefault(torrent_hash, {})[url] = (status, msg)
        changed = [
            torrent_hash
            for torrent_hash, entries in announces.items()
            if torrent_hash in stored
            and (force or stored[torrent_hash] != {a.url: (a.status, a.message) for a in entries})
        ]
        for start in range(0, len(changed), WRITE_BATCH):
            async with self.transaction() as conn:
                for torrent_hash in changed[start : start + WRITE_BATCH]:
                    ref = TorrentRef(instance=instance_id, hash=torrent_hash)
                    await self._write_announces(conn, ref, announces[torrent_hash])
        read = [(now(), instance_id, h) for h in announces if h in stored]
        await self.execute_many(
            "UPDATE torrents SET trackers_at = ? WHERE instance_id = ? AND infohash = ?", read
        )
        if changed:
            self.bump_revision()
        return len(changed)

    async def refresh_announce_failures(self, instance_id: int) -> None:
        """Note since when each torrent's announces all fail. One that is not
        meant to announce, paused or queued, never counts."""
        async with self.transaction() as conn:
            cursor = await conn.execute(
                """UPDATE torrents SET announce_failing_since =
                       CASE WHEN announce_failing_since = 0 THEN trackers_at ELSE 0 END
                   WHERE instance_id = ?1 AND trackers_at > 0
                     AND (announce_failing_since > 0) <> (
                       state_group IN ('downloading', 'seeding')
                       AND state NOT IN ('queuedDL', 'queuedUP')
                       AND EXISTS (SELECT 1 FROM torrent_trackers tt
                                   WHERE tt.instance_id = torrents.instance_id
                                     AND tt.infohash = torrents.infohash)
                       AND NOT EXISTS (SELECT 1 FROM torrent_trackers tt
                                       WHERE tt.instance_id = torrents.instance_id
                                         AND tt.infohash = torrents.infohash
                                         AND tt.status = ?2))""",
                (instance_id, STATUS_WORKING),
            )
            changed = cursor.rowcount
        if changed:
            self.bump_revision()

    async def host_map(self) -> dict[str, int]:
        """Which tracker each known announce host belongs to."""
        return {
            row[0]: row[1]
            for row in await self.fetch_all("SELECT host, tracker_id FROM tracker_hosts")
        }

    async def _write_announces(
        self, conn: aiosqlite.Connection, ref: TorrentRef, announces: list[TorrentTracker]
    ) -> None:
        await conn.execute(
            "DELETE FROM torrent_trackers WHERE instance_id = ? AND infohash = ?",
            (ref.instance, ref.hash),
        )
        if announces:
            await conn.executemany(
                """INSERT INTO torrent_trackers
                       (instance_id, infohash, url, host, status, msg)
                   VALUES (?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
                [
                    (
                        ref.instance,
                        ref.hash,
                        a.url,
                        normalise_host(a.host),
                        a.status,
                        a.message,
                    )
                    for a in announces
                ],
            )

        tracker_id, message, foreign = await self._resolve_attribution(conn, announces)
        await conn.execute(
            """UPDATE torrents SET tracker_id = ?, tracker_msg = ?, unregistered = ?,
                   public_trackers = ?, trackers_at = ?
               WHERE instance_id = ? AND infohash = ?""",
            (
                tracker_id or None,
                message,
                is_unregistered(message),
                bool(tracker_id and foreign),
                now(),
                ref.instance,
                ref.hash,
            ),
        )

    async def _resolve_attribution(
        self, conn: aiosqlite.Connection, announces: list[TorrentTracker]
    ) -> tuple[int, str, bool]:
        """Pick the tracker for a torrent, and say whether any announce
        belongs to none of the known trackers.

        Prefers an exact host match on a working announce, then any exact
        match, then a registrable-domain match which it records so the next
        lookup is an exact hit.
        """
        message = ""
        fallback = 0
        chosen = 0
        chosen_message = ""
        foreign = False

        async def lookup(host: str) -> int:
            cursor = await conn.execute(
                "SELECT tracker_id FROM tracker_hosts WHERE host = ?", (normalise_host(host),)
            )
            row = await cursor.fetchone()
            return int(row[0]) if row else 0

        for announce in announces:
            if not announce.host:
                continue
            if announce.message and not message:
                message = announce.message

            tracker_id = await lookup(announce.host)
            if tracker_id == 0:
                domain = registrable_domain(announce.host)
                if domain:
                    cursor = await conn.execute(
                        """SELECT tracker_id FROM tracker_hosts
                           WHERE host = ? OR host LIKE ? LIMIT 1""",
                        (domain, f"%.{domain}"),
                    )
                    row = await cursor.fetchone()
                    if row:
                        tracker_id = int(row[0])
                        await conn.execute(
                            """INSERT INTO tracker_hosts (host, tracker_id) VALUES (?,?)
                               ON CONFLICT(host) DO NOTHING""",
                            (normalise_host(announce.host), tracker_id),
                        )
            if tracker_id == 0:
                foreign = True
                continue
            if announce.status == STATUS_WORKING and chosen == 0:
                chosen, chosen_message = tracker_id, announce.message
            if fallback == 0:
                fallback = tracker_id
        if chosen:
            return chosen, chosen_message, foreign
        return fallback, message, foreign

    async def public_hosts(self, ref: TorrentRef) -> set[str]:
        """The announce hosts of a torrent that belong to no known tracker."""
        rows = await self.fetch_all(
            """SELECT host FROM torrent_trackers
               WHERE instance_id = ? AND infohash = ? AND host <> ''
                 AND host NOT IN (SELECT host FROM tracker_hosts)""",
            (ref.instance, ref.hash),
        )
        return {row[0] for row in rows}

    async def torrent_trackers(self, ref: TorrentRef) -> list[TorrentTracker]:
        """A torrent's announce list."""
        rows = await self.fetch_all(
            """SELECT url, host, status, msg FROM torrent_trackers
               WHERE instance_id = ? AND infohash = ? ORDER BY url""",
            (ref.instance, ref.hash),
        )
        return [
            TorrentTracker(url=row[0], host=row[1], status=row[2], message=row[3] or "")
            for row in rows
        ]

    async def stale_attributions(
        self, instance_id: int, before: int, limit: int
    ) -> list[tuple[str, str]]:
        """Torrents whose announce list has not been fetched recently, as
        (infohash, infohash_v2).

        The poller works through these on the slow cadence, since each
        needs a per-torrent call.
        """
        rows = await self.fetch_all(
            """SELECT infohash, infohash_v2 FROM torrents
               WHERE instance_id = ? AND trackers_at < ?
               ORDER BY trackers_at ASC LIMIT ?""",
            (instance_id, before, limit),
        )
        return [(row[0], row[1] or "") for row in rows]

    # ── Risk ─────────────────────────────────────────────────────────────

    async def apply_risk(self, updates: list[RiskUpdate]) -> int:
        """Write computed risk states, touching only rows that changed."""
        if not updates:
            return 0
        changed = 0
        async with self.transaction() as conn:
            for update in updates:
                cursor = await conn.execute(
                    """UPDATE torrents SET risk = ?, risk_reason = ?
                       WHERE instance_id = ? AND infohash = ?
                         AND (risk != ? OR risk_reason != ?)""",
                    (
                        update.risk,
                        update.reason,
                        update.ref.instance,
                        update.ref.hash,
                        update.risk,
                        update.reason,
                    ),
                )
                if cursor.rowcount > 0:
                    changed += 1
        if changed:
            self.bump_revision()
        return changed

    async def tracker_usage(self, tracker_id: int) -> list[CategoryUsage]:
        """How a tracker's torrents are organised on the instances.

        The counterpart to the tracker's Prowlarr taxonomy — what the
        tracker offers versus what you actually hold. Grouped by
        (category, tags) rather than per torrent, because qBittorrent
        stores tags as one comma-separated string and those strings repeat
        heavily; splitting happens over the collapsed groups.
        """
        rows = await self.fetch_all(
            """SELECT category, tags, COUNT(*), COALESCE(SUM(size),0)
               FROM torrents WHERE tracker_id = ?
               GROUP BY category, tags""",
            (tracker_id,),
        )

        totals: dict[str, list[Any]] = {}
        order: list[str] = []
        for category, tags, count, size in rows:
            entry = totals.get(category)
            if entry is None:
                entry = [0, 0, {}]
                totals[category] = entry
                order.append(category)
            entry[0] += count
            entry[1] += size
            for tag in split_tags(tags or ""):
                entry[2][tag] = entry[2].get(tag, 0) + count

        out = []
        for category in order:
            torrents, size, tag_counts = totals[category]
            # Busiest tag first; ties alphabetically so the order is stable.
            tags_sorted = sorted(tag_counts.items(), key=lambda kv: (-kv[1], kv[0]))
            out.append(
                CategoryUsage(
                    category=category,
                    torrents=torrents,
                    size_bytes=size,
                    tags=[TagUsage(tag=t, torrents=n) for t, n in tags_sorted],
                )
            )
        out.sort(key=lambda u: (-u.torrents, u.category))
        return out

    async def policy_candidates(self) -> tuple[list[Torrent], dict[str, Policy]]:
        """The torrents a risk pass needs to consider: everything attributed
        to a tracker that declares an obligation."""
        trackers = await self.list_trackers()
        policies = {k.slug: k.policy for k in trackers if k.policy and k.policy.tracked}
        if not policies:
            return [], {}
        slugs = list(policies)
        rows = await self.fetch_all(
            TORRENT_SELECT + f" WHERE k.slug IN ({placeholders(len(slugs))})", slugs
        )
        return [scan_torrent(row) for row in rows], policies
