"""A client for the Prowlarr v1 API.

Prowlarr is the tracker layer: it already maintains several hundred indexer
definitions and their login flows, so this project holds no tracker
credentials and ships no per-site definitions.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import httpx

__all__ = [
    "Category",
    "Client",
    "Config",
    "FlatCategory",
    "Indexer",
    "ProwlarrError",
    "Release",
    "SearchRequest",
    "UnauthorisedError",
    "flatten_categories",
    "newznab_id",
]

MAX_BODY = 32 << 20


class ProwlarrError(Exception):
    """Any failure talking to Prowlarr."""


class UnauthorisedError(ProwlarrError):
    """The API key was rejected."""


@dataclass(frozen=True, slots=True)
class Config:
    base_url: str
    api_key: str
    timeout: float = 30.0


@dataclass(slots=True)
class Category:
    """One entry of an indexer's taxonomy."""

    id: int = 0
    name: str = ""
    sub_categories: list[Category] = field(default_factory=list)


@dataclass(slots=True)
class FlatCategory:
    """One flattened taxonomy entry."""

    id: int
    name: str
    parent: int = 0


@dataclass(slots=True)
class Indexer:
    """One configured tracker in Prowlarr."""

    id: int = 0
    name: str = ""
    definition_name: str = ""
    description: str = ""
    protocol: str = ""
    enable: bool = True
    indexer_urls: list[str] = field(default_factory=list)
    categories: list[Category] = field(default_factory=list)
    fields: dict[str, Any] = field(default_factory=dict)

    @property
    def base_url(self) -> str:
        """The indexer's configured site URL.

        The ``baseUrl`` field is often more accurate than the first entry of
        ``indexerUrls``, which can be a stale mirror.
        """
        value = self.fields.get("baseUrl")
        if isinstance(value, str) and value:
            return value
        return self.indexer_urls[0] if self.indexer_urls else ""


@dataclass(slots=True)
class Release:
    """One search result: a candidate, not yet added anywhere."""

    guid: str = ""
    title: str = ""
    size: int = 0
    seeders: int = 0
    leechers: int = 0
    grabs: int = 0
    publish_date: str = ""
    indexer_id: int = 0
    indexer: str = ""
    download_url: str = ""
    magnet_url: str = ""
    infohash: str = ""
    info_url: str = ""
    protocol: str = ""
    indexer_flags: list[str] = field(default_factory=list)
    categories: list[dict[str, Any]] = field(default_factory=list)

    @property
    def published_at(self) -> int:
        """The publish date as a Unix timestamp, or 0 when absent."""
        if not self.publish_date:
            return 0
        text = self.publish_date.replace("Z", "+00:00")
        try:
            return int(datetime.fromisoformat(text).timestamp())
        except ValueError:
            return 0

    def as_json(self) -> dict[str, Any]:
        return {
            "guid": self.guid,
            "title": self.title,
            "size": self.size,
            "seeders": self.seeders,
            "leechers": self.leechers,
            "grabs": self.grabs,
            "published_at": self.published_at,
            "indexer_id": self.indexer_id,
            "indexer": self.indexer,
            "infohash": self.infohash,
            "info_url": self.info_url,
            "protocol": self.protocol,
            "flags": self.indexer_flags,
            "categories": self.categories,
            # download_url is deliberately absent: it embeds the tracker
            # passkey and must never reach the browser.
        }


@dataclass(slots=True)
class SearchRequest:
    """Scopes a search.

    An unscoped search hits every indexer at once, which is slow and a good
    way to trip tracker rate limits, so callers are expected to set
    ``indexer_ids`` or ``categories``.
    """

    query: str = ""
    indexer_ids: list[int] = field(default_factory=list)
    categories: list[int] = field(default_factory=list)
    type: str = "search"  # search | tvsearch | moviesearch
    limit: int = 0
    offset: int = 0


def _category(raw: dict[str, Any]) -> Category:
    return Category(
        id=int(raw.get("id") or 0),
        name=str(raw.get("name") or ""),
        sub_categories=[_category(c) for c in raw.get("subCategories") or []],
    )


def flatten_categories(
    categories: list[Category], parent: int = 0, out: list[FlatCategory] | None = None
) -> list[FlatCategory]:
    """Walk the nested category tree into a flat list, carrying the parent id.

    Prowlarr nests tracker-native categories under the normalised Newznab
    ones.
    """
    out = [] if out is None else out
    for category in categories:
        out.append(FlatCategory(id=category.id, name=category.name, parent=parent))
        if category.sub_categories:
            flatten_categories(category.sub_categories, category.id, out)
    return out


def newznab_id(category_id: int, parent: int) -> int:
    """Map a tracker-native category id to the normalised Newznab group.

    2000 Movies, 5000 TV, 3000 Audio, and so on. Native ids matter for
    searching; normalised ids matter for filtering consistently across
    trackers.
    """

    def pick(value: int) -> int:
        return (value // 1000) * 1000 if 1000 <= value < 10000 else 0

    return pick(category_id) or pick(parent)


class Client:
    """Talks to one Prowlarr server."""

    def __init__(self, cfg: Config, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        base = cfg.base_url.strip().rstrip("/")
        if not base:
            raise ProwlarrError("prowlarr: base URL is empty")
        if not cfg.api_key:
            raise ProwlarrError("prowlarr: API key is empty")
        self.cfg = Config(
            base_url=base, api_key=cfg.api_key, timeout=cfg.timeout if cfg.timeout > 0 else 30.0
        )
        self._http = httpx.AsyncClient(
            timeout=self.cfg.timeout,
            # The key goes in a header, never a query string, so it cannot
            # end up in a proxy log.
            headers={"X-Api-Key": self.cfg.api_key, "Accept": "application/json"},
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> Client:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def _get(self, path: str, params: Sequence[tuple[str, str]] | None = None) -> bytes:
        """GET, retrying once on a 5xx and never on a 4xx.

        A 4xx will not fix itself, and retrying an authentication failure is
        how a service gets itself rate-limited.
        """
        url = f"{self.cfg.base_url}/api/v1/{path.lstrip('/')}"
        last_error: Exception = ProwlarrError(f"prowlarr: {path}: no attempt made")

        for attempt in range(2):
            try:
                response = await self._http.get(url, params=list(params or []) or None)
            except httpx.HTTPError as err:
                last_error = ProwlarrError(f"prowlarr: {path}: {err}")
            else:
                if response.status_code in (401, 403):
                    raise UnauthorisedError("prowlarr: API key rejected")
                if response.status_code >= 500:
                    last_error = ProwlarrError(f"prowlarr: {path}: HTTP {response.status_code}")
                elif response.status_code != 200:
                    message = response.text.strip()[:200]
                    raise ProwlarrError(f"prowlarr: {path}: HTTP {response.status_code}: {message}")
                else:
                    return response.content[:MAX_BODY]
            if attempt == 0:
                await asyncio.sleep(0.5)
        raise last_error

    def _json(self, body: bytes, what: str) -> Any:
        try:
            return json.loads(body)
        except ValueError as err:
            raise ProwlarrError(f"prowlarr: decoding {what}: {err}") from err

    async def ping(self) -> None:
        """Verify the base URL and key — what save-time validation calls."""
        await self._get("health")

    async def indexers(self) -> list[Indexer]:
        raw = self._json(await self._get("indexer"), "indexers")
        if not isinstance(raw, list):
            raise ProwlarrError("prowlarr: decoding indexers: expected an array")

        out = []
        for entry in raw:
            capabilities = entry.get("capabilities") or {}
            out.append(
                Indexer(
                    id=int(entry.get("id") or 0),
                    name=str(entry.get("name") or ""),
                    definition_name=str(entry.get("definitionName") or ""),
                    description=str(entry.get("description") or ""),
                    protocol=str(entry.get("protocol") or ""),
                    enable=bool(entry.get("enable")),
                    indexer_urls=[str(u) for u in entry.get("indexerUrls") or []],
                    categories=[_category(c) for c in capabilities.get("categories") or []],
                    fields={
                        str(f["name"]): f.get("value")
                        for f in entry.get("fields") or []
                        if isinstance(f, dict) and f.get("name")
                    },
                )
            )
        return out

    async def failing_since(self) -> dict[int, int]:
        """Indexers Prowlarr currently records as failing, by id, with the
        epoch of their first failure in the current run of failures."""
        raw = self._json(await self._get("indexerstatus"), "indexer status")
        if not isinstance(raw, list):
            raise ProwlarrError("prowlarr: decoding indexer status: expected an array")
        out: dict[int, int] = {}
        for entry in raw:
            stamp = entry.get("initialFailure") or entry.get("mostRecentFailure")
            if not stamp:
                continue
            try:
                when = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            except ValueError:
                continue
            out[int(entry.get("indexerId") or 0)] = int(when.timestamp())
        return out

    async def search(self, request: SearchRequest) -> list[Release]:
        params: list[tuple[str, str]] = [
            ("query", request.query),
            ("type", request.type or "search"),
        ]
        params += [("indexerIds", str(i)) for i in request.indexer_ids]
        params += [("categories", str(c)) for c in request.categories]
        if request.limit > 0:
            params.append(("limit", str(request.limit)))
        if request.offset > 0:
            params.append(("offset", str(request.offset)))

        # A list of pairs, not a dict: indexerIds and categories repeat.
        raw = self._json(await self._get("search", params), "search results")
        if not isinstance(raw, list):
            raise ProwlarrError("prowlarr: decoding search results: expected an array")

        out = []
        for entry in raw:
            # This tool manages torrents; usenet results are not actionable.
            if str(entry.get("protocol") or "").lower() == "usenet":
                continue
            out.append(
                Release(
                    guid=str(entry.get("guid") or ""),
                    title=str(entry.get("title") or ""),
                    size=int(entry.get("size") or 0),
                    seeders=int(entry.get("seeders") or 0),
                    leechers=int(entry.get("leechers") or 0),
                    grabs=int(entry.get("grabs") or 0),
                    publish_date=str(entry.get("publishDate") or ""),
                    indexer_id=int(entry.get("indexerId") or 0),
                    indexer=str(entry.get("indexer") or ""),
                    download_url=str(entry.get("downloadUrl") or ""),
                    magnet_url=str(entry.get("magnetUrl") or ""),
                    infohash=str(entry.get("infoHash") or ""),
                    info_url=str(entry.get("infoUrl") or ""),
                    protocol=str(entry.get("protocol") or ""),
                    indexer_flags=[str(f) for f in entry.get("indexerFlags") or []],
                    categories=[c for c in entry.get("categories") or [] if isinstance(c, dict)],
                )
            )
        return out

    async def download(self, download_url: str) -> bytes:
        """Fetch a release's .torrent bytes.

        Always done server-side: the download URL embeds the tracker passkey
        and must never reach the browser.
        """
        if not download_url:
            raise ProwlarrError("prowlarr: release has no download URL")
        try:
            response = await self._http.get(download_url)
        except httpx.HTTPError as err:
            raise ProwlarrError(f"prowlarr: fetching release: {err}") from err

        if response.status_code in (401, 403):
            raise UnauthorisedError("prowlarr: API key rejected")
        if response.status_code != 200:
            raise ProwlarrError(
                f"prowlarr: fetching release: HTTP {response.status_code}: "
                f"{response.text.strip()[:200]}"
            )
        body = response.content
        if not body:
            raise ProwlarrError("prowlarr: release download was empty")
        return body
