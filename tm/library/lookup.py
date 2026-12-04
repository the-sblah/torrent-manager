"""Looking works up on TMDB, in the background.

Movies and series only — TMDB describes nothing else here. A work the
import gave an id to needs one request; any other is searched by its title
and year, and applied only on a confident match: exactly one result whose
title (or original title) is the work's, in the same year where there is
one. Anything less is kept as candidates for a person to pick from, because
a wrong poster on a title is worse than none.

Posters are fetched once, through tm, and kept on disk beside the database:
the browser never calls TMDB, and a library page does not depend on it
being reachable.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import re
from pathlib import Path

import httpx

from tm import logging as tm_logging
from tm.library.parse import title_key
from tm.store import NotFoundError, Store, TmdbCandidate, TmdbConfig, TmdbTarget
from tm.tmdb import TmdbClient, TmdbError, TmdbNotConfigured, TmdbNotFound, TmdbStopped

__all__ = ["TmdbLookup", "confident", "poster_dir"]

INTERVAL = 600.0
STARTUP_DELAY = 60.0
PER_PASS = 200
CANDIDATES = 5
POSTER_SIZE = "w342"
# What a poster path from TMDB looks like. Checked before it becomes a file
# name: the value is stored data, and a path is not trusted because of
# where it came from.
_POSTER_PATH = re.compile(r"^/[A-Za-z0-9_-]{1,64}\.(jpg|jpeg|png|webp)$")


def poster_dir(database_path: str) -> Path:
    """Where posters are cached: beside the database, tm.db → tm-posters/.
    One definition, because the server writes there and a backup reads it."""
    database = Path(database_path)
    return database.parent / f"{database.stem}-posters"


def confident(target: TmdbTarget, results: list[TmdbCandidate]) -> TmdbCandidate | None:
    """The one result that is plainly this work, or None."""
    want = title_key(target.title)
    same = [r for r in results if want in (title_key(r.title), title_key(r.original_title))]
    if target.year:
        dated = [r for r in same if r.year == target.year]
        # A series' year in a release name is often a season's, not the
        # first air date; a single title match is still enough there.
        if dated or target.kind != "series":
            same = dated
    return same[0] if len(same) == 1 else None


class TmdbLookup:
    """A ``run`` loop plus a ``trigger``, like the other workers."""

    def __init__(
        self,
        store: Store,
        poster_dir: Path,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        pace: float | None = None,
    ) -> None:
        self.store = store
        self.poster_dir = poster_dir
        self.transport = transport
        self.pace = pace
        self._log = tm_logging.get("tmdb")
        self._wake = asyncio.Event()
        # Why the last pass stopped short, for Settings: a refused key or a
        # rate limit. Empty once a pass gets through.
        self.error = ""

    def trigger(self) -> None:
        self._wake.set()

    async def _config(self) -> TmdbConfig | None:
        try:
            cfg = await self.store.get_tmdb()
        except NotFoundError:
            return None
        return cfg if cfg.enabled and cfg.api_key else None

    def _client(self, cfg: TmdbConfig) -> TmdbClient:
        kwargs = {} if self.pace is None else {"pace": self.pace}
        return TmdbClient(cfg.api_key, cfg.language, transport=self.transport, **kwargs)

    async def run(self) -> None:
        wait = STARTUP_DELAY
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=wait)
            self._wake.clear()
            wait = INTERVAL
            try:
                done = await self.once()
            except asyncio.CancelledError:
                raise
            except Exception as err:
                self._log.error("tmdb pass failed", error=str(err))
            else:
                if done and not self.error:
                    # More may be waiting; carry on soon rather than in ten
                    # minutes, still paced by the client. A pass that was
                    # stopped waits the full interval, or a saved key.
                    wait = 5.0

    async def once(self, limit: int = PER_PASS) -> int:
        """Look up to ``limit`` works up; how many were looked at."""
        cfg = await self._config()
        if cfg is None:
            self.error = ""
            return 0
        targets = await self.store.tmdb_targets(limit)
        if not targets:
            return 0
        client = self._client(cfg)
        matched = looked = 0
        self.error = ""
        try:
            for target in targets:
                try:
                    if await self._look_up(client, target):
                        matched += 1
                    looked += 1
                except TmdbStopped as err:
                    # Says nothing about this title, so it is not marked.
                    self.error = str(err)
                    self._log.warning("tmdb pass stopped", error=self.error)
                    break
                except TmdbError as err:
                    self._log.warning("tmdb lookup failed", work=target.id, error=str(err))
                    looked += 1
                    # Anything else backs this title off. Left pending, it
                    # would be first in the very next pass, and a title
                    # that always fails would be looked up forever.
                    await self.store.tmdb_failed(target.id)
        finally:
            await client.aclose()
        self._log.info("tmdb pass", looked=looked, matched=matched)
        return looked

    async def _look_up(self, client: TmdbClient, target: TmdbTarget) -> bool:
        if target.tmdb_id:
            try:
                known = await client.details(target.tmdb_type or "movie", target.tmdb_id)
            except TmdbNotFound:
                # The id came from an import, and TMDB has since deleted or
                # merged it. Not a failure to retry: search by title instead.
                self._log.info(
                    "tmdb id gone; searching instead", work=target.id, tmdb_id=target.tmdb_id
                )
                await self.store.forget_tmdb_id(target.id)
                target = dataclasses.replace(target, tmdb_id=0, tmdb_type="")
            else:
                await self.store.apply_tmdb(target.id, known)
                return True
        results = await client.search(target.kind, target.title, target.year)
        if not results and target.year:
            # The year in a name is sometimes a remaster's; try without.
            results = await client.search(target.kind, target.title)
        match = confident(target, results)
        if match is not None:
            # Search results carry a short overview; details are complete.
            await self.store.apply_tmdb(
                target.id, await client.details(match.tmdb_type, match.tmdb_id)
            )
            return True
        ranked = sorted(results, key=lambda r: -r.popularity)[:CANDIDATES]
        await self.store.set_tmdb_candidates(target.id, ranked)
        return False

    # ── On request ───────────────────────────────────────────────────────

    async def search(self, kind: str, query: str, year: int = 0) -> list[TmdbCandidate]:
        """A search a person asked for, from the work view."""
        cfg = await self._config()
        if cfg is None:
            raise TmdbNotConfigured("TMDB is not configured, or switched off")
        client = self._client(cfg)
        try:
            return (await client.search(kind, query, year))[:10]
        finally:
            await client.aclose()

    async def pick(self, work_id: int, tmdb_type: str, tmdb_id: int) -> None:
        """Apply the match a person chose. Their choice, so the title is
        TMDB's even on a work they had renamed — they just asked for it."""
        cfg = await self._config()
        if cfg is None:
            raise TmdbNotConfigured("TMDB is not configured, or switched off")
        client = self._client(cfg)
        try:
            match = await client.details(tmdb_type, tmdb_id)
        finally:
            await client.aclose()
        await self.store.apply_tmdb(work_id, match, override_lock=True)

    async def poster(self, work_id: int) -> Path | None:
        """The work's poster on disk, fetched the first time it is asked
        for. None when it has none, or it cannot be had right now."""
        path = await self.store.poster_path(work_id)
        if not path or not _POSTER_PATH.match(path):
            return None
        local = self.poster_dir / POSTER_SIZE / path.lstrip("/")
        if local.is_file():
            return local
        cfg = await self._config()
        client = TmdbClient(cfg.api_key if cfg else "", transport=self.transport, pace=0)
        try:
            data = await client.poster(path, POSTER_SIZE)
        except TmdbError as err:
            self._log.debug("poster unavailable", work=work_id, error=str(err))
            return None
        finally:
            await client.aclose()
        local.parent.mkdir(parents=True, exist_ok=True)
        # Written beside and renamed, so a half-written file is never served.
        partial = local.with_suffix(local.suffix + ".part")
        partial.write_bytes(data)
        partial.replace(local)
        return local
