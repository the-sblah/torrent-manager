"""Reading the library: lists of works, one work in full, and the
WITH / IGNORED / WITHOUT counts behind every row.

Each tracker says, per subcategory, whether it takes that content
(``allowed``), does not (``ignored``), or has not been asked (unset). For
one row, every tracker lands in at most one bucket:

    present   a release of this row is on it: held (live), or imported
              (dated) — whatever the tracker's setting, since it is there
    ignored   not present, and ignored — by the tracker for this
              subcategory, or by a per-work override
    missing   not present, and allowed: somewhere this could be uploaded

An unset tracker the row is not on is in no bucket: it is not counted. A
per-work override applies in either direction on top of the tracker's
setting — ignoring a tracker for one title, or counting one the tracker's
setting leaves out.
"""

from __future__ import annotations

import base64
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from tm.models import (
    KIND_BOOK,
    KIND_SERIES,
    TRACKER_ALLOWED,
    TRACKER_IGNORED,
    TRACKER_UNSET,
    LibraryRelease,
    PositionEntry,
    PositionGroup,
    ReleasePresence,
    TrackerCounts,
    TrackerState,
    WorkDetail,
    WorkRow,
    WorkText,
)
from tm.store.base import InvalidError, NotFoundError, StoreBase, placeholders

__all__ = ["SORTS", "BrowseQueries", "Decision", "Universe", "WorkFilter", "WorkPage"]

#: Sort orders for a works list. The tiebreaker is always the id, so a page
#: boundary is stable.
SORTS = {
    "title": "w.title COLLATE NOCASE, w.id",
    "-size": "size DESC, w.id",
    "-releases": "releases DESC, w.id",
    "-recent": "w.updated_at DESC, w.id DESC",
    "year": "w.year, w.title COLLATE NOCASE, w.id",
    "-year": "w.year DESC, w.title COLLATE NOCASE, w.id",
    "-unseeded": "unseeded DESC, w.id",
}
#: Bytes of a work's files on disk that no live torrent holds.
UNSEEDED = """(SELECT COALESCE(SUM(d.unseeded_size), 0) FROM disk_items d
               JOIN releases rd ON rd.id = d.release_id WHERE rd.work_id = w.id)"""
DEFAULT_LIMIT = 50
MAX_LIMIT = 200


@dataclass(slots=True)
class WorkFilter:
    # Subcategory ids; empty means every subcategory.
    subcategories: list[int] = field(default_factory=list)
    query: str = ""
    sort: str = "title"
    # Only works with files on disk that no live torrent holds.
    unseeded: bool = False
    limit: int = DEFAULT_LIMIT
    cursor: str = ""


@dataclass(slots=True)
class WorkPage:
    items: list[WorkRow] = field(default_factory=list)
    total: int = 0
    next_cursor: str = ""


@dataclass(slots=True)
class Decision:
    """What one work counts: the trackers it is allowed on and those it
    ignores, each with why (``tracker`` or ``work``)."""

    allowed: set[int]
    ignored: set[int]
    why: dict[int, str]


@dataclass(slots=True)
class Universe:
    """Every tracker, and what each takes per subcategory."""

    trackers: dict[int, tuple[str, str]]  # id → (slug, name)
    states: dict[int, dict[int, str]]  # subcategory id → tracker id → allowed|ignored
    # Retired trackers, named where an imported sighting still mentions one.
    retired: dict[int, tuple[str, str]] = field(default_factory=dict)

    def decide(self, subcategory: int, overrides: dict[int, bool]) -> Decision:
        """The trackers a work in ``subcategory`` is allowed on and ignores."""
        state: dict[int, str] = dict(self.states.get(subcategory, {}))
        why = dict.fromkeys(state, "tracker")
        for tracker, ignored in overrides.items():
            state[tracker] = TRACKER_IGNORED if ignored else TRACKER_ALLOWED
            why[tracker] = "work"
        return Decision(
            allowed={t for t, s in state.items() if s == TRACKER_ALLOWED},
            ignored={t for t, s in state.items() if s == TRACKER_IGNORED},
            why=why,
        )

    def counts(self, present: set[int], decision: Decision) -> TrackerCounts:
        here = present & set(self.trackers)
        return TrackerCounts(
            present=len(here),
            ignored=len(decision.ignored - here),
            missing=len(decision.allowed - here),
        )


def _encode_offset(offset: int) -> str:
    return base64.urlsafe_b64encode(str(offset).encode()).decode().rstrip("=")


def _decode_offset(text: str) -> int:
    try:
        return max(0, int(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)).decode()))
    except (ValueError, UnicodeDecodeError) as err:
        raise InvalidError(f"invalid cursor: {err}") from err


class BrowseQueries(StoreBase):
    """Mixed into :class:`tm.store.Store`."""

    async def library_universe(self) -> Universe:
        trackers: dict[int, tuple[str, str]] = {}
        retired: dict[int, tuple[str, str]] = {}
        for row in await self.fetch_all(
            "SELECT id, slug, name, retired FROM trackers ORDER BY name COLLATE NOCASE, slug"
        ):
            (retired if row[3] else trackers)[row[0]] = (row[1], row[2])
        states: dict[int, dict[int, str]] = {}
        for tracker, subcategory, state in await self.fetch_all(
            "SELECT tracker_id, subcategory_id, state FROM tracker_subcategories"
        ):
            if tracker in trackers:
                states.setdefault(subcategory, {})[tracker] = state
        return Universe(trackers=trackers, states=states, retired=retired)

    # ── Presence ─────────────────────────────────────────────────────────

    async def _release_presence(
        self, release_ids: Sequence[int]
    ) -> tuple[dict[int, set[int]], dict[int, list[tuple[int, str, str, int]]]]:
        """Per release: the trackers it is held on (live), and the imported
        sightings (tracker, url, source, seen_at). Kept apart because a
        tracker can be both, and "held" is the stronger statement."""
        held: dict[int, set[int]] = {}
        imported: dict[int, list[tuple[int, str, str, int]]] = {}
        ids = list(release_ids)
        for start in range(0, len(ids), 900):
            chunk = ids[start : start + 900]
            marks = placeholders(len(chunk))
            for rid, tracker in await self.fetch_all(
                f"""SELECT DISTINCT h.release_id, t.tracker_id FROM release_hashes h
                    JOIN torrents t ON t.infohash = h.infohash
                    WHERE h.release_id IN ({marks}) AND t.tracker_id IS NOT NULL""",
                chunk,
            ):
                held.setdefault(rid, set()).add(tracker)
            for rid, tracker, url, source, seen_at in await self.fetch_all(
                f"""SELECT release_id, tracker_id, url, source, seen_at FROM release_presence
                    WHERE release_id IN ({marks})""",
                chunk,
            ):
                imported.setdefault(rid, []).append((tracker, url, source, seen_at))
        return held, imported

    @staticmethod
    def _present(
        held: dict[int, set[int]],
        imported: dict[int, list[tuple[int, str, str, int]]],
        ids: Iterable[int],
    ) -> set[int]:
        """Every tracker any of these releases is on, held or imported."""
        out: set[int] = set()
        for rid in ids:
            out |= held.get(rid, set())
            out |= {fact[0] for fact in imported.get(rid, [])}
        return out

    async def _overrides(self, work_ids: Iterable[int]) -> dict[int, dict[int, bool]]:
        ids = list(work_ids)
        out: dict[int, dict[int, bool]] = {}
        if not ids:
            return out
        for work, tracker, ignored in await self.fetch_all(
            f"""SELECT work_id, tracker_id, ignored FROM work_ignores
                WHERE work_id IN ({placeholders(len(ids))})""",
            ids,
        ):
            out.setdefault(work, {})[tracker] = bool(ignored)
        return out

    # ── Lists ────────────────────────────────────────────────────────────

    async def works_page(self, f: WorkFilter) -> WorkPage:
        if f.sort not in SORTS:
            raise InvalidError(f"unknown sort {f.sort!r}; expected one of {', '.join(SORTS)}")
        conds: list[str] = []
        args: list[Any] = []
        if f.subcategories:
            conds.append(f"w.subcategory_id IN ({placeholders(len(f.subcategories))})")
            args += f.subcategories
        if f.query.strip():
            # A title match, or any of its releases' names: people search
            # for what they see on the instances as often as for the title.
            conds.append(
                "(w.title LIKE ? OR EXISTS (SELECT 1 FROM releases r2 "
                "WHERE r2.work_id = w.id AND r2.name LIKE ?))"
            )
            like = f"%{f.query.strip()}%"
            args += [like, like]
        if f.unseeded:
            conds.append(f"{UNSEEDED} > 0")
        where = f"WHERE {' AND '.join(conds)}" if conds else ""

        page = WorkPage()
        page.total = int(await self.fetch_value(f"SELECT COUNT(*) FROM works w {where}", args, 0))
        limit = f.limit if 0 < f.limit <= MAX_LIMIT else DEFAULT_LIMIT
        offset = _decode_offset(f.cursor) if f.cursor else 0
        rows = await self.fetch_all(
            f"""SELECT w.id, w.title, w.year, w.kind, w.subcategory_id, c.name,
                       p.slug || '/' || c.slug, w.locked,
                       (SELECT COUNT(*) FROM releases r WHERE r.work_id = w.id) AS releases,
                       (SELECT COALESCE(MAX(r.size), 0) FROM releases r WHERE r.work_id = w.id) AS size,
                       {UNSEEDED} AS unseeded
                FROM works w
                JOIN categories c ON c.id = w.subcategory_id
                JOIN categories p ON p.id = c.parent_id
                {where}
                ORDER BY {SORTS[f.sort]}
                LIMIT ? OFFSET ?""",
            [*args, limit + 1, offset],
        )
        if len(rows) > limit:
            rows = rows[:limit]
            page.next_cursor = _encode_offset(offset + limit)
        page.items = [
            WorkRow(
                id=row[0],
                title=row[1],
                year=row[2],
                kind=row[3],
                subcategory=row[4],
                subcategory_name=row[5],
                path=row[6],
                locked=bool(row[7]),
                releases=row[8],
                unseeded_size=row[10],
            )
            for row in rows
        ]
        await self._fill_rows(page.items)
        return page

    async def _fill_rows(self, rows: list[WorkRow]) -> None:
        """Size, files, positions and tracker counts for a page of rows —
        a fixed number of queries for the page, not a few per row."""
        if not rows:
            return
        by_id = {row.id: row for row in rows}
        releases: dict[int, list[Any]] = {}
        ids = list(by_id)
        for rid, work, size, files, season, season_to, episode, held in await self.fetch_all(
            f"""SELECT r.id, r.work_id, r.size, r.file_count, r.season, r.season_to,
                       r.episode_from,
                       EXISTS (SELECT 1 FROM release_hashes h JOIN torrents t
                               ON t.infohash = h.infohash WHERE h.release_id = r.id)
                FROM releases r WHERE r.work_id IN ({placeholders(len(ids))})""",
            ids,
        ):
            releases.setdefault(work, []).append(
                (rid, size, files, season, season_to, episode, held)
            )

        held, imported = await self._release_presence(
            [r[0] for rs in releases.values() for r in rs]
        )
        universe = await self.library_universe()
        overrides = await self._overrides(ids)

        for work_id, row in by_id.items():
            mine = releases.get(work_id, [])
            row.held = any(r[6] for r in mine)
            if mine:
                # The primary release: held first, then the largest.
                primary = max(mine, key=lambda r: (bool(r[6]), r[1]))
                row.size, row.file_count = primary[1], primary[2]
            if row.kind in (KIND_SERIES, KIND_BOOK):
                row.size = sum(r[1] for r in mine)
                row.file_count = sum(r[2] for r in mine)
                row.seasons = len({r[3] for r in mine if r[3] is not None})
                row.episodes = len({(r[3], r[5]) for r in mine if r[5] is not None})
            on = self._present(held, imported, (r[0] for r in mine))
            row.trackers = universe.counts(
                on, universe.decide(row.subcategory, overrides.get(work_id, {}))
            )

    # ── One work ─────────────────────────────────────────────────────────

    async def work_detail(self, work_id: int) -> WorkDetail:
        row = await self.fetch_one(
            """SELECT w.id, w.title, w.year, w.kind, w.subcategory_id, c.name,
                       p.slug || '/' || c.slug, w.locked,
                       (SELECT COUNT(*) FROM releases r WHERE r.work_id = w.id),
                       w.overview, w.tmdb_id, w.tmdb_type, w.tmdb_state
                FROM works w
                JOIN categories c ON c.id = w.subcategory_id
                JOIN categories p ON p.id = c.parent_id
                WHERE w.id = ?""",
            (work_id,),
        )
        if row is None:
            raise NotFoundError(f"no work {work_id}")
        work = WorkRow(
            id=row[0],
            title=row[1],
            year=row[2],
            kind=row[3],
            subcategory=row[4],
            subcategory_name=row[5],
            path=row[6],
            locked=bool(row[7]),
            releases=row[8],
        )
        await self._fill_rows([work])
        detail = WorkDetail(
            work=work, overview=row[9], tmdb_id=row[10], tmdb_type=row[11], tmdb_state=row[12]
        )

        release_ids = [
            r[0]
            for r in await self.fetch_all(
                """SELECT id FROM releases WHERE work_id = ?
                   ORDER BY season IS NULL, season, episode_from IS NULL, episode_from, name""",
                (work_id,),
            )
        ]
        detail.releases = await self.releases_by_id(release_ids)
        held, imported = await self._release_presence(release_ids)
        universe = await self.library_universe()
        overrides = (await self._overrides([work_id])).get(work_id, {})
        decision = universe.decide(work.subcategory, overrides)
        texts: dict[int, list[str]] = {}
        if release_ids:
            for rid, kind in await self.fetch_all(
                f"""SELECT release_id, kind FROM release_texts
                    WHERE release_id IN ({placeholders(len(release_ids))}) ORDER BY kind""",
                release_ids,
            ):
                texts.setdefault(rid, []).append(kind)

        for release in detail.releases:
            release.trackers = universe.counts(
                self._present(held, imported, [release.id]), decision
            )
            release.texts = texts.get(release.id, [])
            release.presence = [
                ReleasePresence(
                    tracker=(
                        universe.trackers.get(tracker)
                        or universe.retired.get(tracker)
                        or (str(tracker), "")
                    )[0],
                    url=url,
                    source=source,
                    seen_at=seen_at,
                )
                for tracker, url, source, seen_at in imported.get(release.id, [])
            ]

        detail.trackers = self._tracker_states(
            universe, detail.releases, held, imported, decision, overrides
        )
        detail.groups = self._position_groups(
            work.kind, detail.releases, held, imported, universe, decision
        )
        return detail

    @staticmethod
    def _tracker_states(
        universe: Universe,
        releases: list[LibraryRelease],
        held: dict[int, set[int]],
        imported: dict[int, list[tuple[int, str, str, int]]],
        decision: Decision,
        overrides: dict[int, bool],
    ) -> list[TrackerState]:
        held_on: set[int] = set()
        imported_on: dict[int, tuple[str, int]] = {}
        for release in releases:
            held_on |= held.get(release.id, set())
            for tracker, url, _source, seen_at in imported.get(release.id, []):
                # The most recent sighting is the one worth showing.
                if tracker not in imported_on or seen_at > imported_on[tracker][1]:
                    imported_on[tracker] = (url, seen_at)
        states: list[TrackerState] = []
        for tracker, (slug, name) in universe.trackers.items():
            state = TrackerState(slug=slug, name=name, override=overrides.get(tracker))
            if tracker in held_on:
                state.state, state.via = "present", "held"
            elif tracker in imported_on:
                state.state, state.via = "present", "imported"
                state.url, state.seen_at = imported_on[tracker]
            elif tracker in decision.ignored:
                state.state, state.via = "ignored", decision.why[tracker]
            elif tracker in decision.allowed:
                state.state, state.via = "missing", decision.why[tracker]
            else:
                # Neither allowed nor ignored: not counted.
                state.state = TRACKER_UNSET
            states.append(state)
        order = {"present": 0, "missing": 1, "ignored": 2, TRACKER_UNSET: 3}
        states.sort(key=lambda s: (order[s.state], s.name.lower()))
        return states

    @staticmethod
    def _position_groups(
        kind: str,
        releases: list[LibraryRelease],
        held: dict[int, set[int]],
        imported: dict[int, list[tuple[int, str, str, int]]],
        universe: Universe,
        decision: Decision,
    ) -> list[PositionGroup]:
        """Seasons and their episodes for a series; volumes for a book.
        Every group and entry carries its own counts, over the releases
        that cover it."""
        if kind not in (KIND_SERIES, KIND_BOOK) or not releases:
            return []

        def count(ids: list[int]) -> TrackerCounts:
            return universe.counts(BrowseQueries._present(held, imported, ids), decision)

        def entry_label(r: LibraryRelease) -> str:
            if r.episode_from is None:
                return "Season pack" if kind == KIND_SERIES else "Unnumbered"
            prefix = "E" if kind == KIND_SERIES else "Tome "
            width = 2 if kind == KIND_SERIES else 0
            first = f"{prefix}{r.episode_from:0{width}d}"
            if r.episode_to is not None:
                return (
                    f"{first}–{r.episode_to:0{width}d}"
                    if kind == KIND_SERIES
                    else f"{first}–{r.episode_to}"
                )
            return first

        groups: dict[tuple[Any, ...], PositionGroup] = {}
        entries: dict[tuple[Any, ...], PositionEntry] = {}
        for r in releases:
            if kind == KIND_BOOK:
                gkey: tuple[Any, ...] = ("volumes",)
                label = "Volumes"
            elif r.season_to is not None:
                gkey = ("pack", r.season, r.season_to)
                label = f"Seasons {r.season}–{r.season_to}"
            elif r.season is None:
                gkey = ("none",)
                label = "Unnumbered"
            else:
                gkey = ("season", r.season)
                label = f"Season {r.season}"
            group = groups.get(gkey)
            if group is None:
                group = groups[gkey] = PositionGroup(
                    label=label,
                    season=r.season if kind == KIND_SERIES else None,
                    season_to=r.season_to if kind == KIND_SERIES else None,
                )
            ekey = (*gkey, r.episode_from, r.episode_to)
            entry = entries.get(ekey)
            if entry is None:
                entry = entries[ekey] = PositionEntry(
                    label=entry_label(r), episode_from=r.episode_from, episode_to=r.episode_to
                )
                group.entries.append(entry)
            entry.releases.append(r.id)

        def group_order(key: tuple[Any, ...]) -> tuple[Any, ...]:
            rank = {"season": 0, "pack": 1, "volumes": 0, "none": 2}[key[0]]
            return (rank, *(k if k is not None else -1 for k in key[1:]))

        out = [groups[k] for k in sorted(groups, key=group_order)]
        for group in out:
            # Packs (no episode) first, then episodes in order.
            group.entries.sort(
                key=lambda e: (e.episode_from is not None, e.episode_from or 0, e.episode_to or 0)
            )
            for entry in group.entries:
                entry.trackers = count(entry.releases)
            group.trackers = count([i for e in group.entries for i in e.releases])
        return out

    async def work_texts(self, work_id: int) -> list[WorkText]:
        """Every text of a work's releases, in one go: the work page shows
        the descriptions and gathers the images out of all of them.

        Screenshots pasted while preparing an upload are kept against the
        content (its ``layout_key``), not a release; they belong to each
        release with that layout."""
        if await self.fetch_value("SELECT 1 FROM works WHERE id = ?", (work_id,)) is None:
            raise NotFoundError(f"no work {work_id}")
        rows = await self.fetch_all(
            """SELECT t.release_id, t.kind, t.body FROM release_texts t
               JOIN releases r ON r.id = t.release_id
               WHERE r.work_id = ? AND t.body != ''
               UNION ALL
               SELECT r.id, 'screenshots', d.screenshots FROM content_drafts d
               JOIN releases r ON r.layout_key = d.layout_key
               WHERE r.work_id = ? AND r.layout_key != '' AND d.screenshots != ''
               ORDER BY 1, 2""",
            (work_id, work_id),
        )
        return [WorkText(release=row[0], kind=row[1], body=row[2]) for row in rows]

    async def release_text(self, release_id: int, kind: str) -> str:
        body = await self.fetch_value(
            "SELECT body FROM release_texts WHERE release_id = ? AND kind = ?", (release_id, kind)
        )
        if body is None:
            raise NotFoundError(f"release {release_id} has no {kind} text")
        return str(body)
