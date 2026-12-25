"""Cross-seed: its settings, its runs and what they found."""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Any

from tm import secret
from tm.models import (
    LABELS,
    MATCH_STATES,
    RUN_PAUSED,
    RUN_RUNNING,
    CrossSeedFilters,
    CrossSeedMatch,
    CrossSeedRun,
    CrossSeedSettings,
    InstanceSSH,
    TrackerRef,
)
from tm.store.base import InvalidError, NotFoundError, StoreBase, now, placeholders

__all__ = ["CrossSeedQueries", "RunSource", "SourceTorrent"]

_MATCH_COLUMNS = """m.id, m.run_id, m.source_key, m.instance_id, i.name, m.source_hash,
    m.source_name, m.save_path, m.tracker_id, k.slug, k.name, m.title, m.size, m.infohash,
    m.kind, m.renamed, m.state, m.evidence, m.error, m.created_at, m.updated_at"""
_MATCH_FROM = """cross_seed_matches m
    LEFT JOIN instances i ON i.id = m.instance_id
    LEFT JOIN trackers k ON k.id = m.tracker_id"""
_RUN_COLUMNS = """id, state, trackers, filters, again, position, total, searched, skipped,
    found, error, started_at, finished_at"""


@dataclass(slots=True)
class SourceTorrent:
    """A complete torrent a run may look for elsewhere."""

    instance: int
    infohash: str
    name: str
    size: int
    category: str
    save_path: str
    layout_key: str
    piece_digest: str


@dataclass(slots=True)
class RunSource:
    """One content of a run, in the order it is worked through."""

    run_id: int
    position: int
    source_key: str
    instance: int
    infohash: str
    name: str
    size: int


def _match(row: Any) -> CrossSeedMatch:
    return CrossSeedMatch(
        id=row[0],
        run_id=row[1] or 0,
        source_key=row[2],
        instance=row[3],
        instance_name=row[4] or "",
        source_hash=row[5] or "",
        source_name=row[6] or "",
        save_path=row[7] or "",
        tracker=TrackerRef(slug=row[9], name=row[10]) if row[9] else None,
        title=row[11] or "",
        size=row[12] or 0,
        infohash=row[13] or "",
        kind=row[14],
        renamed=bool(row[15]),
        state=row[16],
        evidence=json.loads(row[17] or "{}"),
        error=row[18] or "",
        created_at=row[19],
        updated_at=row[20],
    )


def _run(row: Any) -> CrossSeedRun:
    return CrossSeedRun(
        id=row[0],
        state=row[1],
        trackers=json.loads(row[2] or "[]"),
        filters=CrossSeedFilters.model_validate_json(row[3] or "{}"),
        again=bool(row[4]),
        position=row[5],
        total=row[6],
        searched=row[7],
        skipped=row[8],
        found=row[9],
        error=row[10] or "",
        started_at=row[11],
        finished_at=row[12] or 0,
    )


class CrossSeedQueries(StoreBase):
    """Mixed into :class:`tm.store.Store`."""

    # ── Settings ─────────────────────────────────────────────────────────

    async def cross_seed_settings(self) -> CrossSeedSettings:
        row = await self.fetch_one(
            """SELECT auto_proven, partial, partial_threshold, small_file_bytes,
                      size_tolerance, delay_s, research_days, min_size_bytes, label, tag,
                      category
               FROM cross_seed_settings WHERE id = 1"""
        )
        if row is None:
            return CrossSeedSettings()
        return CrossSeedSettings(
            auto_proven=bool(row[0]),
            partial=bool(row[1]),
            partial_threshold=row[2],
            small_file_bytes=row[3],
            size_tolerance=row[4],
            delay_s=row[5],
            research_days=row[6],
            min_size_bytes=row[7],
            label=row[8],
            tag=row[9],
            category=row[10],
        )

    async def set_cross_seed_settings(self, s: CrossSeedSettings) -> CrossSeedSettings:
        if s.label not in LABELS:
            raise InvalidError(f"label: one of {', '.join(LABELS)}")
        s = s.model_copy(update={"tag": s.tag.strip(), "category": s.category.strip()})
        if s.label in ("tag", "both") and (not s.tag or "," in s.tag):
            raise InvalidError("the tag is needed, without a comma")
        if s.label in ("category", "both") and not s.category:
            raise InvalidError("the category is needed")
        if not 0.5 <= s.partial_threshold <= 1:
            raise InvalidError("the partial threshold is between 50% and 100%")
        if not 0 <= s.size_tolerance <= 0.2:
            raise InvalidError("the size tolerance is between 0% and 20%")
        if s.delay_s < 1 or s.research_days < 0 or s.min_size_bytes < 0:
            raise InvalidError("the delay is at least a second; no figure is negative")
        if s.small_file_bytes < 0:
            raise InvalidError("the small-file limit cannot be negative")
        await self.execute(
            """UPDATE cross_seed_settings SET auto_proven = ?, partial = ?,
                 partial_threshold = ?, small_file_bytes = ?, size_tolerance = ?, delay_s = ?,
                 research_days = ?, min_size_bytes = ?, label = ?, tag = ?, category = ?
               WHERE id = 1""",
            (
                s.auto_proven,
                s.partial,
                s.partial_threshold,
                s.small_file_bytes,
                s.size_tolerance,
                s.delay_s,
                s.research_days,
                s.min_size_bytes,
                s.label,
                s.tag,
                s.category,
            ),
        )
        self.bump_revision()
        return await self.cross_seed_settings()

    # ── SSH ──────────────────────────────────────────────────────────────

    async def ssh_key(self) -> tuple[str, str] | None:
        """tm's SSH key: (private key in OpenSSH form, public key line)."""
        row = await self.fetch_one("SELECT private_enc, public_key FROM ssh_identity WHERE id = 1")
        if row is None or self.box is None:
            return None
        try:
            return self.box.open(row[0], secret.ad("ssh-key", 1)), row[1]
        except secret.UndecryptableError as err:
            raise InvalidError("tm's SSH key cannot be decrypted: make a new one") from err

    async def save_ssh_key(self, private: str, public: str) -> None:
        if self.box is None:
            raise InvalidError("no encryption key: an SSH key cannot be kept")
        await self.execute(
            """INSERT INTO ssh_identity (id, private_enc, public_key, created_at)
               VALUES (1, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET private_enc = excluded.private_enc,
                 public_key = excluded.public_key, created_at = excluded.created_at""",
            (self.box.seal(private, secret.ad("ssh-key", 1)), public, now()),
        )

    async def instance_ssh(self, instance_id: int) -> InstanceSSH:
        row = await self.fetch_one(
            """SELECT ssh_host, ssh_port, ssh_user, ssh_mappings, ssh_data_roots, ssh_link_dir,
                      ssh_host_key
               FROM instances WHERE id = ?""",
            (instance_id,),
        )
        if row is None:
            raise NotFoundError(f"no instance {instance_id}")
        return InstanceSSH(
            host=row[0],
            port=row[1],
            user=row[2],
            mappings=row[3],
            data_roots=row[4],
            link_dir=row[5],
            host_key=row[6],
        )

    async def ssh_instances(self) -> list[int]:
        """Instances whose storage tm can reach."""
        rows = await self.fetch_all(
            "SELECT id FROM instances WHERE ssh_host != '' AND ssh_user != '' ORDER BY id"
        )
        return [int(r[0]) for r in rows]

    async def set_instance_ssh(self, instance_id: int, ssh: InstanceSSH) -> InstanceSSH:
        """Replace it; an empty host forgets it. A changed host or port
        forgets the recorded host key: the next test records the new one."""
        from tm.crossseed.paths import PathMap, clean_lines

        before = await self.instance_ssh(instance_id)
        clean = InstanceSSH(
            host=ssh.host.strip(),
            port=ssh.port,
            user=ssh.user.strip(),
            mappings=clean_lines(ssh.mappings),
            data_roots=clean_lines(ssh.data_roots),
            link_dir=ssh.link_dir.strip().rstrip("/"),
        )
        if clean.host:
            if not clean.user:
                raise InvalidError("the SSH user is needed")
            if not 1 <= clean.port <= 65535:
                raise InvalidError("the SSH port is between 1 and 65535")
            if any(c in clean.host + clean.user for c in " \t\n@/"):
                raise InvalidError("the host and user are a name each, without spaces, @ or /")
            try:
                paths = PathMap.parse(clean.mappings)
                for root in [*clean.data_roots.splitlines(), clean.link_dir]:
                    if root:
                        paths.to_host(root)
            except ValueError as err:
                raise InvalidError(str(err)) from err
        same_host = (before.host, before.port) == (clean.host, clean.port)
        clean.host_key = before.host_key if same_host else ""
        await self.execute(
            """UPDATE instances SET ssh_host = ?, ssh_port = ?, ssh_user = ?, ssh_mappings = ?,
                 ssh_data_roots = ?, ssh_link_dir = ?, ssh_host_key = ?
               WHERE id = ?""",
            (
                clean.host,
                clean.port,
                clean.user,
                clean.mappings,
                clean.data_roots,
                clean.link_dir,
                clean.host_key,
                instance_id,
            ),
        )
        self.bump_revision()
        return clean

    async def save_host_key(self, instance_id: int, host_key: str) -> None:
        await self.execute(
            "UPDATE instances SET ssh_host_key = ? WHERE id = ?", (host_key, instance_id)
        )

    # ── Sources ──────────────────────────────────────────────────────────

    async def cross_seed_sources(
        self, filters: CrossSeedFilters, min_size: int
    ) -> list[SourceTorrent]:
        """Complete torrents matching ``filters``, with their content keys
        when the content scan has them."""
        # The progress may be held in memory, but not that it is complete.
        where = ["t.progress >= 1", "t.size >= ?"]
        args: list[Any] = [min_size]
        if filters.instances:
            where.append(f"t.instance_id IN ({placeholders(len(filters.instances))})")
            args += filters.instances
        if filters.categories:
            where.append(f"t.category IN ({placeholders(len(filters.categories))})")
            args += filters.categories
        rows = await self.fetch_all(
            f"""SELECT t.instance_id, t.infohash, t.name, t.size, t.category, t.save_path,
                       COALESCE(c.layout_key, ''), COALESCE(c.piece_digest, '')
                FROM torrents t
                JOIN instances i ON i.id = t.instance_id AND i.enabled = 1
                LEFT JOIN torrent_content c ON c.infohash = t.infohash AND c.status = 'ok'
                WHERE {" AND ".join(where)}
                ORDER BY t.added_on, t.instance_id, t.infohash""",
            args,
        )
        return [SourceTorrent(*row) for row in rows]

    async def trackers_holding(self, source_key: str) -> set[int]:
        """The trackers a content is already on: every torrent sharing its
        layout key, or the torrent itself when the key is an infohash."""
        rows = await self.fetch_all(
            """SELECT DISTINCT t.tracker_id FROM torrents t
               LEFT JOIN torrent_content c ON c.infohash = t.infohash
               WHERE t.tracker_id IS NOT NULL AND (c.layout_key = ? OR t.infohash = ?)""",
            (source_key, source_key),
        )
        return {int(r[0]) for r in rows}

    async def last_searched(self, source_key: str) -> dict[int, int]:
        rows = await self.fetch_all(
            "SELECT tracker_id, searched_at FROM cross_seed_searches WHERE source_key = ?",
            (source_key,),
        )
        return {int(r[0]): int(r[1]) for r in rows}

    async def save_searches(self, source_key: str, tracker_ids: list[int]) -> None:
        at = now()
        async with self.transaction() as conn:
            for tracker_id in tracker_ids:
                await conn.execute(
                    """INSERT INTO cross_seed_searches (source_key, tracker_id, searched_at)
                       VALUES (?, ?, ?)
                       ON CONFLICT(source_key, tracker_id)
                       DO UPDATE SET searched_at = excluded.searched_at""",
                    (source_key, tracker_id, at),
                )

    # ── Runs ─────────────────────────────────────────────────────────────

    async def create_cross_seed_run(
        self,
        trackers: list[int],
        filters: CrossSeedFilters,
        again: bool,
        sources: list[tuple[str, int, str, str, int]],
    ) -> CrossSeedRun:
        """Start a run over ``sources`` — (key, instance, infohash, name,
        size), in order. One run at a time."""
        if not trackers:
            raise InvalidError("choose at least one tracker to search")
        if await self.active_cross_seed_run() is not None:
            raise InvalidError("a run is already going: pause or cancel it first")
        at = now()
        async with self.transaction() as conn:
            cursor = await conn.execute(
                """INSERT INTO cross_seed_runs
                     (trackers, filters, again, total, started_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    json.dumps(trackers),
                    filters.model_dump_json(),
                    again,
                    len(sources),
                    at,
                    at,
                ),
            )
            run_id = int(cursor.lastrowid or 0)
            await conn.executemany(
                """INSERT INTO cross_seed_run_sources
                     (run_id, position, source_key, instance_id, infohash, name, size)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                [(run_id, i, *source) for i, source in enumerate(sources)],
            )
        self.bump_revision()
        return await self.cross_seed_run(run_id)

    async def cross_seed_run(self, run_id: int) -> CrossSeedRun:
        row = await self.fetch_one(
            f"SELECT {_RUN_COLUMNS} FROM cross_seed_runs WHERE id = ?", (run_id,)
        )
        if row is None:
            raise NotFoundError(f"no cross-seed run {run_id}")
        return _run(row)

    async def active_cross_seed_run(self) -> CrossSeedRun | None:
        """The run going or paused, if any."""
        row = await self.fetch_one(
            f"""SELECT {_RUN_COLUMNS} FROM cross_seed_runs
                WHERE state IN (?, ?) ORDER BY id DESC LIMIT 1""",
            (RUN_RUNNING, RUN_PAUSED),
        )
        return _run(row) if row else None

    async def cross_seed_runs(self, limit: int = 20) -> list[CrossSeedRun]:
        rows = await self.fetch_all(
            f"SELECT {_RUN_COLUMNS} FROM cross_seed_runs ORDER BY id DESC LIMIT ?", (limit,)
        )
        return [_run(r) for r in rows]

    async def set_cross_seed_run_state(self, run_id: int, state: str, error: str = "") -> None:
        finished = state not in (RUN_RUNNING, RUN_PAUSED)
        if (
            await self.execute(
                """UPDATE cross_seed_runs SET state = ?, error = ?, updated_at = ?,
                     finished_at = CASE WHEN ? THEN ? ELSE 0 END
                   WHERE id = ?""",
                (state, error, now(), finished, now(), run_id),
            )
            == 0
        ):
            raise NotFoundError(f"no cross-seed run {run_id}")
        self.bump_revision()

    async def run_source(self, run_id: int, position: int) -> RunSource | None:
        row = await self.fetch_one(
            """SELECT run_id, position, source_key, instance_id, infohash, name, size
               FROM cross_seed_run_sources WHERE run_id = ? AND position = ?""",
            (run_id, position),
        )
        return RunSource(*row) if row else None

    async def finish_run_source(
        self, run_id: int, position: int, outcome: str, detail: str = "", found: int = 0
    ) -> None:
        """Record what became of a source and move the run past it."""
        searched = outcome == "searched"
        async with self.transaction() as conn:
            await conn.execute(
                """UPDATE cross_seed_run_sources SET outcome = ?, detail = ?
                   WHERE run_id = ? AND position = ?""",
                (outcome, detail, run_id, position),
            )
            await conn.execute(
                """UPDATE cross_seed_runs SET position = ? + 1, updated_at = ?,
                     searched = searched + ?, skipped = skipped + ?, found = found + ?
                   WHERE id = ?""",
                (position, now(), searched, not searched, found, run_id),
            )
        self.bump_revision()

    async def run_sources(self, run_id: int, limit: int = 200) -> list[dict[str, Any]]:
        rows = await self.fetch_all(
            """SELECT position, name, size, outcome, detail FROM cross_seed_run_sources
               WHERE run_id = ? AND outcome != '' ORDER BY position DESC LIMIT ?""",
            (run_id, limit),
        )
        return [
            {"position": r[0], "name": r[1], "size": r[2], "outcome": r[3], "detail": r[4]}
            for r in rows
        ]

    # ── Matches ──────────────────────────────────────────────────────────

    async def known_cross_seed_guids(self, instance_id: int, guids: list[str]) -> set[str]:
        """Releases already compared for this instance: not fetched again."""
        if not guids:
            return set()
        rows = await self.fetch_all(
            f"""SELECT guid FROM cross_seed_matches
                WHERE instance_id = ? AND guid IN ({placeholders(len(guids))})""",
            [instance_id, *guids],
        )
        return {r[0] for r in rows}

    async def save_cross_seed_match(self, match: CrossSeedMatch, guid: str, torrent: bytes) -> int:
        """Record a compared release; its .torrent is sealed, and kept only
        while it may still be added."""
        if self.box is None:
            raise InvalidError("no encryption key: a release's .torrent cannot be kept")
        at = now()
        async with self.transaction() as conn:
            cursor = await conn.execute(
                """INSERT INTO cross_seed_matches
                     (run_id, source_key, instance_id, source_hash, source_name, save_path,
                      tracker_id, guid, title, size, infohash, kind, renamed, state, evidence,
                      error, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?,
                           (SELECT id FROM trackers WHERE slug = ?), ?, ?, ?, ?, ?, ?, ?, ?,
                           ?, ?, ?)
                   ON CONFLICT(guid, instance_id) DO NOTHING""",
                (
                    match.run_id or None,
                    match.source_key,
                    match.instance,
                    match.source_hash,
                    match.source_name,
                    match.save_path,
                    match.tracker.slug if match.tracker else "",
                    guid,
                    match.title,
                    match.size,
                    match.infohash,
                    match.kind,
                    match.renamed,
                    match.state,
                    json.dumps(match.evidence),
                    match.error,
                    at,
                    at,
                ),
            )
            match_id = int(cursor.lastrowid or 0) if cursor.rowcount else 0
            if match_id and torrent:
                sealed = self.box.seal(
                    base64.b64encode(torrent).decode(), secret.ad("cross-seed-torrent", match_id)
                )
                await conn.execute(
                    "UPDATE cross_seed_matches SET torrent_enc = ? WHERE id = ?",
                    (sealed, match_id),
                )
        self.bump_revision()
        return match_id

    async def cross_seed_match(self, match_id: int) -> CrossSeedMatch:
        row = await self.fetch_one(
            f"SELECT {_MATCH_COLUMNS} FROM {_MATCH_FROM} WHERE m.id = ?", (match_id,)
        )
        if row is None:
            raise NotFoundError(f"no cross-seed match {match_id}")
        return _match(row)

    async def cross_seed_torrent(self, match_id: int) -> bytes:
        """A match's .torrent, opened."""
        blob = await self.fetch_value(
            "SELECT torrent_enc FROM cross_seed_matches WHERE id = ?", (match_id,)
        )
        if not blob or self.box is None:
            raise NotFoundError("the release's .torrent is no longer kept")
        try:
            plain = self.box.open(blob, secret.ad("cross-seed-torrent", match_id))
        except secret.UndecryptableError as err:
            raise NotFoundError("the release's .torrent cannot be decrypted") from err
        return base64.b64decode(plain)

    async def cross_seed_matches(
        self, *, states: list[str] | None = None, run_id: int = 0, limit: int = 200
    ) -> list[CrossSeedMatch]:
        where: list[str] = ["1 = 1"]
        args: list[Any] = []
        if states:
            unknown = [s for s in states if s not in MATCH_STATES]
            if unknown:
                raise InvalidError(f"unknown state {unknown[0]!r}")
            where.append(f"m.state IN ({placeholders(len(states))})")
            args += states
        if run_id:
            where.append("m.run_id = ?")
            args.append(run_id)
        rows = await self.fetch_all(
            f"""SELECT {_MATCH_COLUMNS} FROM {_MATCH_FROM}
                WHERE {" AND ".join(where)} ORDER BY m.id DESC LIMIT ?""",
            [*args, limit],
        )
        return [_match(r) for r in rows]

    async def cross_seed_counts(self) -> dict[str, int]:
        rows = await self.fetch_all("SELECT state, COUNT(*) FROM cross_seed_matches GROUP BY state")
        return {r[0]: int(r[1]) for r in rows}

    async def set_cross_seed_match(
        self,
        match_id: int,
        state: str,
        *,
        error: str = "",
        evidence: dict[str, Any] | None = None,
        checking_at: int | None = None,
        only_from: tuple[str, ...] = (),
    ) -> bool:
        """Move a match to ``state``; with ``only_from``, only from one of
        those — False when it was elsewhere. A match done with drops its
        .torrent."""
        sets = ["state = ?", "error = ?", "updated_at = ?"]
        args: list[Any] = [state, error, now()]
        if evidence is not None:
            sets.append("evidence = ?")
            args.append(json.dumps(evidence))
        if checking_at is not None:
            sets.append("checking_at = ?")
            args.append(checking_at)
        if state in ("seeding", "no_match"):
            sets.append("torrent_enc = NULL")
        where = "id = ?"
        args.append(match_id)
        if only_from:
            where += f" AND state IN ({placeholders(len(only_from))})"
            args += list(only_from)
        changed = await self.execute(
            f"UPDATE cross_seed_matches SET {', '.join(sets)} WHERE {where}", args
        )
        self.bump_revision()
        return changed > 0

    async def cross_seed_checking_since(self, match_id: int) -> int:
        return int(
            await self.fetch_value(
                "SELECT checking_at FROM cross_seed_matches WHERE id = ?", (match_id,), default=0
            )
        )
