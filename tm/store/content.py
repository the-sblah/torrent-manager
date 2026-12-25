"""Content identity: the scan's state, and the groups it produces."""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field
from typing import Any

from tm.models import (
    CONTENT_RETRY,
    Content,
    ContentGroup,
    ContentMember,
    ScanState,
    TrackerRef,
)
from tm.store.base import NotFoundError, StoreBase, StoreError, now, placeholders
from tm.store.torrents import TORRENT_SELECT, scan_torrent

__all__ = [
    "ContentGroupDetail",
    "ContentQueries",
    "GroupFilter",
    "GroupPage",
    "ScanCandidate",
    "ScanProgress",
]

MAX_LAST_ERROR = 300
DEFAULT_GROUP_LIMIT = 100
MAX_GROUP_LIMIT = 500


@dataclass(frozen=True, slots=True)
class ScanCandidate:
    """One infohash still to be looked at, with an instance known to hold it."""

    hash: str
    instance: int


@dataclass(slots=True)
class ScanProgress:
    """The scan's state plus the counts behind it."""

    state: ScanState = field(default_factory=ScanState)
    torrents: int = 0
    hashes: int = 0
    scanned: int = 0
    pending: int = 0
    retry: int = 0
    unsupported: int = 0
    groups: int = 0

    @property
    def done(self) -> bool:
        """Whether the sweep has nothing left to look at."""
        return self.pending == 0

    def as_json(self) -> dict[str, Any]:
        return {
            "paused": self.state.paused,
            "sweep": self.state.sweep,
            "sweep_started": self.state.sweep_started,
            "last_run_at": self.state.last_run_at,
            "scanned_total": self.state.scanned_total,
            "torrents": self.torrents,
            "hashes": self.hashes,
            "scanned": self.scanned,
            "pending": self.pending,
            "retry": self.retry,
            "unsupported": self.unsupported,
            "groups": self.groups,
        }


@dataclass(slots=True)
class GroupFilter:
    """Scopes a group listing."""

    #: Defaults to 2 — content on only one torrent is not yet a group worth
    #: listing.
    min_hashes: int = 0
    missing_only: bool = False
    query: str = ""
    tracker: str = ""
    limit: int = 0
    cursor: str = ""


@dataclass(slots=True)
class GroupPage:
    items: list[ContentGroup] = field(default_factory=list)
    next_cursor: str = ""
    total: int = 0
    revision: int = 0

    def as_json(self) -> dict[str, Any]:
        return {
            "items": [g.model_dump() for g in self.items],
            **({"next_cursor": self.next_cursor} if self.next_cursor else {}),
            "total": self.total,
            "revision": self.revision,
        }


@dataclass(slots=True)
class ContentGroupDetail:
    """One group with its members and its near misses."""

    group: ContentGroup = field(default_factory=ContentGroup)
    torrents: list[ContentMember] = field(default_factory=list)
    related: list[ContentMember] = field(default_factory=list)

    def as_json(self) -> dict[str, Any]:
        out = self.group.model_dump()
        out["torrents"] = [m.model_dump() for m in self.torrents]
        out["related"] = [m.model_dump() for m in self.related]
        return out


#: Aggregates one row per layout key.
#:
#: Counts are DISTINCT on purpose: `members` counts (instance, infohash)
#: pairs and `hashes` counts infohashes, and the two differ whenever the
#: same torrent sits on two instances.
GROUP_SELECT = """
    SELECT c.layout_key,
           MIN(t.name),
           MAX(c.content_size),
           MAX(c.file_count),
           COUNT(*),
           COUNT(DISTINCT t.infohash),
           COUNT(DISTINCT NULLIF(c.piece_digest,'')),
           COALESCE(SUM(CASE WHEN t.trackers_at = 0 THEN 1 ELSE 0 END),0)
    FROM torrent_content c
    JOIN torrents t ON t.infohash = c.infohash
    WHERE c.status = 'ok' AND c.layout_key != ''"""


def retry_delay(attempts: int) -> int:
    """Back off exponentially, capped at a day.

    A torrent whose export keeps failing must not be retried every sweep
    forever.
    """
    delay = 3600
    for _ in range(1, max(attempts, 1)):
        if delay >= 86400:
            break
        delay *= 2
    return min(delay, 86400)


def scan_group(row: Any) -> ContentGroup:
    group = ContentGroup(
        key=row[0],
        sample_name=row[1] or "",
        content_size=row[2] or 0,
        file_count=row[3] or 0,
        members=row[4],
        hashes=row[5],
        variants=row[6],
        unattributed=row[7],
    )
    # One distinct digest across the whole group means every member proved
    # identical. More means at least one could not be proven — which is not
    # the same as being different.
    group.verified = group.variants == 1 and group.hashes > 1
    return group


def mark_variants(members: list[ContentMember]) -> None:
    """Partition members by piece digest.

    Verification is a pairwise property, not an absolute one: a member is
    proven identical *to the members sharing its digest*. A member alone in
    its variant is unproven, never "different" — a different piece length
    hashes identical bytes differently.
    """
    index: dict[str, int] = {}
    counts: dict[str, int] = {}
    for member in members:
        if not member.piece_digest:
            continue
        index.setdefault(member.piece_digest, len(index))
        counts[member.piece_digest] = counts.get(member.piece_digest, 0) + 1
    for member in members:
        if not member.piece_digest:
            member.variant = -1
            continue
        member.variant = index[member.piece_digest]
        member.verified = counts[member.piece_digest] > 1


def _encode_group_cursor(size: int, key: str) -> str:
    raw = json.dumps({"s": size, "k": key}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_group_cursor(text: str) -> tuple[int, str]:
    try:
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
        data = json.loads(raw)
        return int(data["s"]), str(data["k"])
    except Exception as err:
        raise StoreError(f"invalid cursor: {err}") from err


class ContentQueries(StoreBase):
    """Mixed into :class:`tm.store.Store`."""

    # ── The scan ─────────────────────────────────────────────────────────

    async def next_scan_batch(
        self, cursor: str, algo: int, max_attempts: int, at: int, limit: int
    ) -> tuple[list[ScanCandidate], str]:
        """Walk the infohash key space forward from a cursor.

        A sweep rather than an oldest-first queue because the rows live in
        torrent_content while the work list lives in torrents: walking the
        infohash index from a cursor is one forward scan, and the cursor is
        the only progress state that has to survive a restart.

        Fewer rows than *limit* means the sweep reached the end.
        """
        rows = await self.fetch_all(
            """SELECT t.infohash, MIN(t.instance_id)
               FROM torrents t
               LEFT JOIN torrent_content c ON c.infohash = t.infohash
               WHERE t.infohash > ?
                 AND (c.infohash IS NULL
                      OR c.algo < ?
                      OR (c.status = 'retry' AND c.next_attempt_at <= ? AND c.attempts < ?))
               GROUP BY t.infohash
               ORDER BY t.infohash
               LIMIT ?""",
            (cursor, algo, at, max_attempts, limit),
        )
        candidates = [ScanCandidate(hash=row[0], instance=row[1]) for row in rows]
        return candidates, candidates[-1].hash if candidates else cursor

    async def save_content(self, content: Content) -> None:
        """Record one torrent's identity."""
        last_error = content.last_error[:MAX_LAST_ERROR]
        next_attempt = (
            content.scanned_at + retry_delay(content.attempts)
            if content.status == CONTENT_RETRY
            else 0
        )
        await self.execute(
            """INSERT INTO torrent_content (infohash, status, algo, layout_key, loose_key,
                   piece_digest, piece_length, file_count, content_size, private, base_name,
                   attempts, last_error, scanned_at, next_attempt_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(infohash) DO UPDATE SET
                   status=excluded.status, algo=excluded.algo, layout_key=excluded.layout_key,
                   loose_key=excluded.loose_key, piece_digest=excluded.piece_digest,
                   piece_length=excluded.piece_length, file_count=excluded.file_count,
                   content_size=excluded.content_size, private=excluded.private,
                   base_name=excluded.base_name, attempts=excluded.attempts,
                   last_error=excluded.last_error, scanned_at=excluded.scanned_at,
                   next_attempt_at=excluded.next_attempt_at""",
            (
                content.infohash,
                content.status,
                content.algo,
                content.layout_key,
                content.loose_key,
                content.piece_digest,
                content.piece_length,
                content.file_count,
                content.content_size,
                content.private,
                content.base_name,
                content.attempts,
                last_error,
                content.scanned_at,
                next_attempt,
            ),
        )
        self.bump_revision()

    async def content_for(self, infohash: str) -> Content:
        row = await self.fetch_one(
            """SELECT infohash, status, algo, layout_key, loose_key, piece_digest,
                      piece_length, file_count, content_size, private, base_name,
                      attempts, last_error, scanned_at
               FROM torrent_content WHERE infohash = ?""",
            (infohash,),
        )
        if row is None:
            raise NotFoundError(f"no content identity for {infohash}")
        return Content(
            infohash=row[0],
            status=row[1],
            algo=row[2],
            layout_key=row[3] or "",
            loose_key=row[4] or "",
            piece_digest=row[5] or "",
            piece_length=row[6] or 0,
            file_count=row[7] or 0,
            content_size=row[8] or 0,
            private=bool(row[9]),
            base_name=row[10] or "",
            attempts=row[11] or 0,
            last_error=row[12] or "",
            scanned_at=row[13] or 0,
        )

    async def rearm_content(self, hashes: list[str] | None = None) -> int:
        """Put rows back in the queue.

        With no hashes it re-arms everything, which is what a key-algorithm
        change needs.
        """
        sql = "UPDATE torrent_content SET status='retry', attempts=0, next_attempt_at=0, algo=0"
        args: list[Any] = []
        if hashes:
            sql += f" WHERE infohash IN ({placeholders(len(hashes))})"
            args = list(hashes)
        count = await self.execute(sql, args)
        self.bump_revision()
        return count

    async def prune_orphan_content(self) -> int:
        """Drop identities for torrents no longer mirrored anywhere."""
        return await self.execute(
            "DELETE FROM torrent_content WHERE infohash NOT IN (SELECT infohash FROM torrents)"
        )

    # ── Scan state ───────────────────────────────────────────────────────

    async def scan_state(self) -> ScanState:
        row = await self.fetch_one(
            """SELECT cursor, paused, sweep, sweep_started, last_run_at, scanned_total
               FROM content_scan WHERE id = 1"""
        )
        if row is None:
            return ScanState()
        return ScanState(
            cursor=row[0] or "",
            paused=bool(row[1]),
            sweep=row[2] or 0,
            sweep_started=row[3] or 0,
            last_run_at=row[4] or 0,
            scanned_total=row[5] or 0,
        )

    async def save_scan_progress(
        self, cursor: str, sweep: int, sweep_started: int, done: int
    ) -> None:
        await self.execute(
            """UPDATE content_scan
               SET cursor=?, sweep=?, sweep_started=?, last_run_at=?, updated_at=?,
                   scanned_total = scanned_total + ?
               WHERE id = 1""",
            (cursor, sweep, sweep_started, now(), now(), done),
        )

    async def set_scan_paused(self, paused: bool) -> None:
        """Persist the pause flag.

        It is a row rather than process state because ``tm content pause``
        has to stop a scan running inside a separate ``tm serve``; the two
        share only this database.
        """
        await self.execute(
            "UPDATE content_scan SET paused=?, updated_at=? WHERE id = 1", (paused, now())
        )
        self.bump_revision()

    async def scan_progress(self) -> ScanProgress:
        progress = ScanProgress(state=await self.scan_state())

        row = await self.fetch_one("SELECT COUNT(*), COUNT(DISTINCT infohash) FROM torrents")
        if row is not None:
            progress.torrents, progress.hashes = row

        row = await self.fetch_one(
            """SELECT COALESCE(SUM(CASE WHEN c.status = 'ok' THEN 1 ELSE 0 END),0),
                      COALESCE(SUM(CASE WHEN c.status = 'retry' THEN 1 ELSE 0 END),0),
                      COALESCE(SUM(CASE WHEN c.status = 'unsupported' THEN 1 ELSE 0 END),0)
               FROM torrent_content c
               WHERE c.infohash IN (SELECT infohash FROM torrents)"""
        )
        if row is not None:
            progress.scanned, progress.retry, progress.unsupported = row

        progress.pending = max(0, progress.hashes - progress.scanned - progress.unsupported)
        progress.groups = int(
            await self.fetch_value(
                """SELECT COUNT(*) FROM (
                       SELECT layout_key FROM torrent_content
                       WHERE status = 'ok' AND layout_key != ''
                         AND infohash IN (SELECT infohash FROM torrents)
                       GROUP BY layout_key HAVING COUNT(*) > 1)""",
                default=0,
            )
        )
        return progress

    # ── Groups ───────────────────────────────────────────────────────────

    async def content_groups(self, f: GroupFilter) -> GroupPage:
        """List groups, largest first.

        The order is (content_size DESC, layout_key ASC): the size is what a
        reader actually scans for, and the key breaks ties. The pair is
        unique, which is what keeps keyset pages from repeating or skipping.
        """
        page = GroupPage(revision=self.revision)
        where, where_args = self._group_where(f)
        having, having_args = self._group_having(f)

        page.total = int(
            await self.fetch_value(
                f"SELECT COUNT(*) FROM ({GROUP_SELECT}{where} GROUP BY c.layout_key{having})",
                [*where_args, *having_args],
                default=0,
            )
        )

        limit = f.limit if 0 < f.limit <= MAX_GROUP_LIMIT else DEFAULT_GROUP_LIMIT
        sql = GROUP_SELECT + where
        args = list(where_args)
        if f.cursor:
            size, key = _decode_group_cursor(f.cursor)
            # Descending on size, ascending on the key tiebreaker.
            sql += " AND (c.content_size < ? OR (c.content_size = ? AND c.layout_key > ?))"
            args += [size, size, key]
        args += having_args
        sql += (
            f" GROUP BY c.layout_key{having}"
            " ORDER BY MAX(c.content_size) DESC, c.layout_key ASC LIMIT ?"
        )
        args.append(limit + 1)

        page.items = [scan_group(row) for row in await self.fetch_all(sql, args)]
        if len(page.items) > limit:
            page.items = page.items[:limit]
            last = page.items[-1]
            page.next_cursor = _encode_group_cursor(last.content_size, last.key)
        await self._attach_group_trackers(page.items)
        return page

    @staticmethod
    def _group_where(f: GroupFilter) -> tuple[str, list[Any]]:
        conds: list[str] = []
        args: list[Any] = []
        if f.query.strip():
            # Select the *groups* that contain a matching member, rather
            # than filtering rows before the GROUP BY. Filtering rows shrinks
            # the group, and a group whose matching member is in the minority
            # then falls below min_hashes and disappears entirely — so
            # searching for a release you can see would return nothing.
            conds.append(
                """c.layout_key IN (
                       SELECT c2.layout_key FROM torrent_content c2
                       JOIN torrents t2 ON t2.infohash = c2.infohash
                       WHERE t2.name LIKE ?)"""
            )
            args.append(f"%{f.query.strip()}%")
        if f.tracker:
            conds.append(
                """c.layout_key IN (
                       SELECT c2.layout_key FROM torrent_content c2
                       JOIN torrents t2 ON t2.infohash = c2.infohash
                       JOIN trackers k2 ON k2.id = t2.tracker_id
                       WHERE k2.slug = ?)"""
            )
            args.append(f.tracker)
        if not conds:
            return "", []
        return " AND " + " AND ".join(conds), args

    @staticmethod
    def _group_having(f: GroupFilter) -> tuple[str, list[Any]]:
        minimum = f.min_hashes if f.min_hashes > 0 else 2
        having = " HAVING COUNT(DISTINCT t.infohash) >= ?"
        args: list[Any] = [minimum]
        if f.missing_only:
            # Absent from at least one tracker in the denominator, which is
            # defined by upload_targets and is deliberately not every
            # tracker in the database.
            having += """ AND COUNT(DISTINCT t.tracker_id) < (
                SELECT COUNT(*) FROM trackers k WHERE EXISTS (
                    SELECT 1 FROM torrents t3 WHERE t3.tracker_id = k.id)
                   OR EXISTS (SELECT 1 FROM tracker_policies p WHERE p.tracker_id = k.id))"""
        return having, args

    async def upload_targets(self) -> list[TrackerRef]:
        """The denominator for "which trackers is this content missing from":
        the trackers this operator plausibly has an account on.

        Every tracker in the database is the wrong answer — after a Prowlarr
        sync that is every indexer Prowlarr knows about, most of which you
        have no account on, and every group would show a wall of false
        "missing" chips. Trackers with a declared policy only is also wrong:
        most operators never fill policies in, so the denominator would
        usually be empty and the feature would look broken.

        Holding a torrent OR having declared a policy covers both "I seed
        here" and "I care about here", and needs no new configuration.
        """
        rows = await self.fetch_all(
            """SELECT k.slug, k.name FROM trackers k
               WHERE EXISTS (SELECT 1 FROM torrents t WHERE t.tracker_id = k.id)
                  OR EXISTS (SELECT 1 FROM tracker_policies p WHERE p.tracker_id = k.id)
               ORDER BY k.name COLLATE NOCASE, k.slug"""
        )
        return [TrackerRef(slug=row[0], name=row[1]) for row in rows]

    async def _attach_group_trackers(self, groups: list[ContentGroup]) -> None:
        """Fill in which trackers hold each group's content and which are
        missing it — one query for the page rather than one per group."""
        if not groups:
            return
        targets = await self.upload_targets()
        keys = [g.key for g in groups]
        rows = await self.fetch_all(
            f"""SELECT c.layout_key, k.slug
                FROM torrent_content c
                JOIN torrents t ON t.infohash = c.infohash
                JOIN trackers k ON k.id = t.tracker_id
                WHERE c.layout_key IN ({placeholders(len(keys))})
                GROUP BY c.layout_key, k.slug""",
            keys,
        )
        present: dict[str, set[str]] = {}
        for key, slug in rows:
            present.setdefault(key, set()).add(slug)

        for group in groups:
            on = present.get(group.key, set())
            group.on = [t for t in targets if t.slug in on]
            group.missing_from = [t for t in targets if t.slug not in on]

    async def content_group(self, key: str) -> ContentGroupDetail:
        """Read one group in full."""
        row = await self.fetch_one(
            GROUP_SELECT + " AND c.layout_key = ? GROUP BY c.layout_key", (key,)
        )
        # An aggregate with no matching rows still returns a row, with a
        # NULL key — which is "no such group", not an empty group.
        if row is None or row[0] is None:
            raise NotFoundError(f"no content group {key}")

        detail = ContentGroupDetail(group=scan_group(row))
        await self._attach_group_trackers([detail.group])

        detail.torrents = await self._content_members("c.layout_key = ?", (key,))
        mark_variants(detail.torrents)

        # Near misses: the same shape, a different layout. These are the
        # "minor difference" cases — an extra file, a resized one, a renamed
        # single file — which are exactly what gets an upload rejected.
        loose = await self.fetch_value(
            "SELECT loose_key FROM torrent_content WHERE layout_key = ? LIMIT 1", (key,), default=""
        )
        if loose:
            detail.related = await self._content_members(
                "c.loose_key = ? AND c.layout_key != ?", (loose, key)
            )
        return detail

    async def _content_members(self, cond: str, args: tuple[Any, ...]) -> list[ContentMember]:
        """Read the torrents whose identity matches a predicate.

        It reuses TORRENT_SELECT unchanged and fills the piece digests in a
        second pass. Splicing extra columns into the shared read constant
        would have worked today and broken silently the next time that
        constant's column order changed.
        """
        rows = await self.fetch_all(
            TORRENT_SELECT
            + f" WHERE t.infohash IN (SELECT c.infohash FROM torrent_content c WHERE {cond})"
            + " ORDER BY i.name, t.name",
            args,
        )
        torrents = [self._with_live(scan_torrent(row)) for row in rows]
        await self._attach_cross_seed(torrents)

        digests = await self._piece_digests([t.hash for t in torrents])
        out = []
        for t in torrents:
            member = ContentMember(**t.model_dump())
            member.piece_digest = digests.get(t.hash, "")
            out.append(member)
        return out

    async def _piece_digests(self, hashes: list[str]) -> dict[str, str]:
        unique = list(dict.fromkeys(hashes))
        if not unique:
            return {}
        rows = await self.fetch_all(
            f"SELECT infohash, piece_digest FROM torrent_content "
            f"WHERE infohash IN ({placeholders(len(unique))})",
            unique,
        )
        return {row[0]: row[1] or "" for row in rows}
