"""A small TMDB client: search, details, and posters.

TMDB accepts two kinds of credential: a v3 API key (a short hex string, sent
as a query parameter) and a v4 read access token (a long JWT, sent as a
bearer header). Either works here; which one it is, is told by its shape.

Requests are paced — TMDB allows far more, but a library of tens of
thousands of titles is looked up over hours in the background, not in a
burst, and nothing about it is urgent.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

from tm.store import TmdbCandidate

__all__ = [
    "API",
    "IMAGES",
    "TmdbClient",
    "TmdbError",
    "TmdbNotConfigured",
    "TmdbNotFound",
    "TmdbStopped",
]

API = "https://api.themoviedb.org/3"
IMAGES = "https://image.tmdb.org/t/p"
#: Seconds between requests.
PACE = 0.25


class TmdbError(Exception):
    pass


class TmdbStopped(TmdbError):
    """An answer that says nothing about the title asked for — a refused
    key, a rate limit — and would be the same for the next one."""


class TmdbNotConfigured(TmdbError):
    """No key, or lookups switched off."""


class TmdbNotFound(TmdbError):
    """TMDB has no such entry — an id that was deleted or merged there."""


def _year(date: str | None) -> int:
    return int(date[:4]) if date and len(date) >= 4 and date[:4].isdigit() else 0


def candidate(raw: dict[str, Any], tmdb_type: str) -> TmdbCandidate:
    """A search result or a details payload, whichever type it is."""
    if tmdb_type == "tv":
        title, original, date = raw.get("name"), raw.get("original_name"), raw.get("first_air_date")
    else:
        title, original, date = raw.get("title"), raw.get("original_title"), raw.get("release_date")
    return TmdbCandidate(
        tmdb_id=int(raw.get("id") or 0),
        tmdb_type=tmdb_type,
        title=str(title or original or ""),
        year=_year(date),
        overview=str(raw.get("overview") or ""),
        poster_path=str(raw.get("poster_path") or ""),
        original_title=str(original or ""),
        popularity=float(raw.get("popularity") or 0.0),
    )


class TmdbClient:
    def __init__(
        self,
        api_key: str,
        language: str = "fr-FR",
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        pace: float = PACE,
    ) -> None:
        self.language = language
        self.pace = pace
        self._last = 0.0
        self._params: dict[str, str] = {}
        headers = {"Accept": "application/json"}
        if api_key.startswith("eyJ"):
            headers["Authorization"] = f"Bearer {api_key}"
        else:
            self._params["api_key"] = api_key
        self._http = httpx.AsyncClient(headers=headers, timeout=20.0, transport=transport)
        # Images come from a CDN that needs no credential, so they go through
        # a client that has none to send.
        self._images = httpx.AsyncClient(timeout=20.0, transport=transport)

    async def aclose(self) -> None:
        await self._http.aclose()
        await self._images.aclose()

    async def _wait(self) -> None:
        delay = self._last + self.pace - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        self._last = time.monotonic()

    async def _get(self, path: str, **params: Any) -> dict[str, Any]:
        await self._wait()
        query = {
            **self._params,
            "language": self.language,
            **{k: v for k, v in params.items() if v},
        }
        try:
            response = await self._http.get(f"{API}{path}", params=query)
        except httpx.HTTPError as err:
            raise TmdbError(f"tmdb: {path}: {err}") from err
        if response.status_code == 401:
            raise TmdbStopped("tmdb: the API key was refused")
        if response.status_code == 429:
            # Rate limited despite the pacing: back off and let the next
            # pass try again rather than hammering.
            raise TmdbStopped("tmdb: rate limited")
        if response.status_code == 404:
            raise TmdbNotFound(f"tmdb: {path}: not found")
        if response.status_code >= 400:
            raise TmdbError(f"tmdb: {path}: HTTP {response.status_code}")
        body = response.json()
        if not isinstance(body, dict):
            raise TmdbError(f"tmdb: {path}: unexpected answer")
        return body

    async def search(self, kind: str, title: str, year: int = 0) -> list[TmdbCandidate]:
        """Search movies (kind ``movie``) or TV (kind ``series``)."""
        if kind == "series":
            body = await self._get("/search/tv", query=title, first_air_date_year=year or None)
            tmdb_type = "tv"
        else:
            body = await self._get("/search/movie", query=title, year=year or None)
            tmdb_type = "movie"
        return [candidate(r, tmdb_type) for r in body.get("results") or [] if isinstance(r, dict)]

    async def details(self, tmdb_type: str, tmdb_id: int) -> TmdbCandidate:
        path = f"/tv/{tmdb_id}" if tmdb_type == "tv" else f"/movie/{tmdb_id}"
        return candidate(await self._get(path), "tv" if tmdb_type == "tv" else "movie")

    async def poster(self, poster_path: str, size: str = "w342") -> bytes:
        """Image bytes. The image CDN needs no credential."""
        await self._wait()
        try:
            response = await self._images.get(f"{IMAGES}/{size}{poster_path}")
        except httpx.HTTPError as err:
            raise TmdbError(f"tmdb: poster {poster_path}: {err}") from err
        if response.status_code != 200:
            raise TmdbError(f"tmdb: poster {poster_path}: HTTP {response.status_code}")
        return response.content
