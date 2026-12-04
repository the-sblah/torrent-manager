"""Prowlarr joined to the local mirror.

Syncs tracker identity and taxonomy, proxies search, and annotates results
with what is already on the instances. Prowlarr is optional throughout —
without it, tracker grouping still works from announce hosts and search is
simply unavailable.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from tm import logging as tm_logging
from tm import metrics, prowlarr
from tm.content.keys import normalise_release
from tm.models import Category, Tracker, TrackerRef
from tm.store import NotFoundError, Store
from tm.store.hosts import host_from_announce, normalise_host

__all__ = [
    "Item",
    "NotConfiguredError",
    "Result",
    "SearchRequest",
    "Service",
    "SyncResult",
    "slug_for",
    "slugify",
]

#: How long a result set is cached, so paging and re-sorting in the UI do
#: not re-hit trackers.
SEARCH_TTL = 60.0
#: How long a release stays resolvable by guid for grabbing. Longer than the
#: search cache: an operator may deliberate before grabbing.
RELEASE_TTL = 900.0


class NotConfiguredError(Exception):
    """No Prowlarr server is set up.

    Callers turn this into a hidden search view, not an error page.
    """


@dataclass(slots=True)
class IndexerError:
    """One indexer that failed. A dead tracker must not blank the page."""

    tracker: str
    error: str

    def as_json(self) -> dict[str, str]:
        return {"tracker": self.tracker, "error": self.error}


@dataclass(slots=True)
class SyncResult:
    """Summarises an indexer sync.

    Failures are per indexer and do not stop the others: one tracker
    Prowlarr cannot describe must not cost you every tracker listed after
    it.
    """

    indexers: int = 0
    trackers: int = 0
    hosts: int = 0
    categories: int = 0
    skipped: int = 0
    failed: list[IndexerError] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.failed

    def as_json(self) -> dict[str, Any]:
        return {
            "indexers": self.indexers,
            "trackers": self.trackers,
            "hosts": self.hosts,
            "categories": self.categories,
            "skipped": self.skipped,
            "failed": [f.as_json() for f in self.failed],
            "warnings": self.warnings,
        }


@dataclass(slots=True)
class SearchRequest:
    """The API-facing search, before scoping is resolved."""

    query: str = ""
    trackers: list[str] = field(default_factory=list)  # tracker slugs
    categories: list[int] = field(default_factory=list)
    type: str = "search"
    limit: int = 0


@dataclass(slots=True)
class LocalInfo:
    """What the mirror already knows about a release."""

    present_on: list[int] = field(default_factory=list)
    cross_seed_candidate: bool = False
    candidate_on: list[int] = field(default_factory=list)

    def as_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "present_on": self.present_on,
            "cross_seed_candidate": self.cross_seed_candidate,
        }
        if self.candidate_on:
            out["candidate_on"] = self.candidate_on
        return out


@dataclass(slots=True)
class Item:
    """One annotated search result."""

    guid: str = ""
    title: str = ""
    tracker: TrackerRef = field(default_factory=TrackerRef)
    categories: list[Category] = field(default_factory=list)
    size: int = 0
    seeders: int = 0
    leechers: int = 0
    grabs: int = 0
    published_at: int = 0
    infohash: str = ""
    info_url: str = ""
    flags: list[str] = field(default_factory=list)
    downloadable: bool = False
    local: LocalInfo = field(default_factory=LocalInfo)

    def as_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "guid": self.guid,
            "title": self.title,
            "tracker": self.tracker.model_dump(),
            "size": self.size,
            "seeders": self.seeders,
            "leechers": self.leechers,
            "grabs": self.grabs,
            "published_at": self.published_at,
            "downloadable": self.downloadable,
            "local": self.local.as_json(),
        }
        if self.categories:
            out["categories"] = [c.model_dump() for c in self.categories]
        if self.infohash:
            out["infohash"] = self.infohash
        # Omitted when empty, as in the Go build. The results table guards
        # both — `info_url` in a ternary, `flags` behind `|| []`.
        if self.info_url:
            out["info_url"] = self.info_url
        if self.flags:
            out["flags"] = self.flags
        return out


@dataclass(slots=True)
class Result:
    """An annotated search response."""

    items: list[Item] = field(default_factory=list)
    indexers_queried: int = 0
    indexers_failed: list[IndexerError] = field(default_factory=list)

    def as_json(self) -> dict[str, Any]:
        return {
            "items": [i.as_json() for i in self.items],
            "indexers_queried": self.indexers_queried,
            "indexers_failed": [f.as_json() for f in self.indexers_failed],
        }


def slugify(name: str) -> str:
    """Lowercase and reduce a name to a stable key."""
    out: list[str] = []
    last_dash = True
    for char in name.strip().lower():
        if char.isascii() and char.isalnum():
            out.append(char)
            last_dash = False
        elif not last_dash:
            out.append("-")
            last_dash = True
    return "".join(out).strip("-")


def slug_for(indexer: prowlarr.Indexer) -> str:
    """Derive a stable local key for an indexer.

    The definition name is preferred because it survives a tracker
    rebranding, which keeps its policy attached.
    """
    return slugify(indexer.definition_name.strip() or indexer.name)


def indexer_hosts(indexer: prowlarr.Indexer) -> list[str]:
    """Collect the hosts Prowlarr knows for an indexer.

    Announce hosts often differ from site hosts, so observed announce hosts
    are merged in separately by attribution.
    """
    out: list[str] = []
    seen: set[str] = set()
    for raw in [*indexer.indexer_urls, indexer.base_url]:
        host = host_from_announce(raw) or normalise_host(raw)
        if host and host not in seen:
            seen.add(host)
            out.append(host)
    return out


class Service:
    """Owns Prowlarr access."""

    def __init__(self, store: Store) -> None:
        self.store = store
        self._log = tm_logging.get("indexer")
        self._searches: dict[str, tuple[float, Result]] = {}
        self._releases: dict[str, tuple[float, prowlarr.Release]] = {}

    async def _client(self) -> prowlarr.Client:
        """Build a client from the stored configuration."""
        try:
            cfg = await self.store.get_prowlarr()
        except NotFoundError as err:
            raise NotConfiguredError("Prowlarr is not configured") from err
        if not cfg.enabled:
            raise NotConfiguredError("Prowlarr is configured but disabled")
        if cfg.undecryptable:
            raise NotConfiguredError(
                "the stored Prowlarr API key cannot be read; re-enter it in settings"
            )
        return prowlarr.Client(prowlarr.Config(base_url=cfg.base_url, api_key=cfg.api_key))

    async def test(self, base_url: str, api_key: str) -> int:
        """Verify a candidate configuration before it is saved, so a wrong
        key is reported in the form rather than in a log line nobody reads."""
        async with prowlarr.Client(prowlarr.Config(base_url=base_url, api_key=api_key)) as client:
            await client.ping()
            return len([i for i in await client.indexers() if i.protocol.lower() != "usenet"])

    # ── Sync ─────────────────────────────────────────────────────────────

    async def sync(self) -> SyncResult:
        """Pull indexers, their announce hosts and their taxonomy.

        Idempotent: running it twice changes nothing the second time. A
        tracker whose indexer disappeared is never deleted — a disabled
        indexer does not mean the torrents stopped seeding.

        An indexer that cannot be saved is recorded and skipped, not fatal.
        Aborting the loop used to mean one malformed indexer silently cost
        you every indexer Prowlarr happened to list after it.
        """
        result = SyncResult()
        client = await self._client()
        try:
            indexers = await client.indexers()
        except Exception as err:
            metrics.prowlarr_up.set(0)
            await self.store.set_prowlarr_sync_result(str(err))
            raise
        finally:
            await client.aclose()
        metrics.prowlarr_up.set(1)

        # Process in a stable order so "the first claim wins" below means
        # the same thing on every run. Prowlarr's own ordering is not
        # guaranteed, and an unstable winner would flip attribution back and
        # forth between runs.
        indexers.sort(key=lambda i: i.id)

        # An indexer keeps the slug it was first stored under. Deriving it
        # afresh breaks once a tracker is removed: generic Torznab
        # definitions all derive "torznab", so freeing that key made the
        # next one claim it and fork a duplicate tracker. Pre-claiming the
        # stored slugs also keeps a new indexer off an existing one's row.
        known = await self.store.prowlarr_slugs()
        claimed_slug: dict[str, int] = {slug: pid for pid, slug in known.items()}
        claimed_host: dict[str, int] = {}

        for indexer in indexers:
            # Usenet indexers are skipped: this tool manages torrents.
            if indexer.protocol.lower() == "usenet":
                result.skipped += 1
                continue
            result.indexers += 1
            try:
                await self._sync_indexer(
                    indexer, known.get(indexer.id, ""), claimed_slug, claimed_host, result
                )
            except Exception as err:
                label = indexer.name or slug_for(indexer) or str(indexer.id)
                result.failed.append(IndexerError(tracker=label, error=str(err)))
                self._log.warning(
                    "indexer did not sync; continuing with the rest",
                    indexer=label,
                    prowlarr_id=indexer.id,
                    error=str(err),
                )

        # Record the outcome either way, so Settings does not show a stale
        # "last synced" after a run that partly failed.
        summary = ""
        if not result.ok:
            summary = (
                f"{len(result.failed)} of {result.indexers} indexer(s) failed: "
                f"{result.failed[0].tracker}"
            )
        await self.store.set_prowlarr_sync_result(summary)
        if result.ok:
            metrics.prowlarr_sync_timestamp.set(time.time())

        log = self._log.info if result.ok else self._log.warning
        log(
            "prowlarr sync complete",
            indexers=result.indexers,
            hosts=result.hosts,
            categories=result.categories,
            skipped=result.skipped,
            failed=len(result.failed),
            warnings=len(result.warnings),
        )
        return result

    async def _sync_indexer(
        self,
        indexer: prowlarr.Indexer,
        stored_slug: str,
        claimed_slug: dict[str, int],
        claimed_host: dict[str, int],
        result: SyncResult,
    ) -> None:
        """Save one indexer.

        Everything it can fail at is scoped to that indexer, so the caller
        can carry on with the next one.
        """
        slug = stored_slug or slug_for(indexer)
        if not slug:
            raise ValueError(f"indexer {indexer.id} has no name to derive a key from")

        # Two Prowlarr entries for the same tracker — a site and its API
        # variant, say — share a definition name and so a slug. Upserting
        # both would silently merge them into one row, and whichever synced
        # last would win. Give the later one its own key instead.
        owner = claimed_slug.get(slug)
        if owner is not None and owner != indexer.id:
            disambiguated = f"{slug}-{indexer.id}"
            result.warnings.append(
                f"{slug!r} and Prowlarr indexer {indexer.id} both derive the key "
                f"{slug!r}; the latter is stored as {disambiguated!r}"
            )
            slug = disambiguated
        claimed_slug[slug] = indexer.id

        tracker_id = await self.store.upsert_tracker(
            Tracker(
                slug=slug,
                name=indexer.name,
                site_url=indexer.base_url,
                prowlarr_id=indexer.id,
                prowlarr_synced=True,
            )
        )
        result.trackers += 1

        for host in indexer_hosts(indexer):
            # A host belongs to exactly one tracker. When two indexers in
            # the same run claim it, the first wins and keeps it:
            # reassigning on every sync would flip thousands of torrents'
            # attribution back and forth. A genuine move still works,
            # because this only guards conflicts *within* a run.
            host_owner = claimed_host.get(host)
            if host_owner is not None and host_owner != indexer.id:
                result.warnings.append(
                    f"announce host {host!r} is claimed by more than one indexer; keeping the first"
                )
                continue
            await self.store.add_tracker_host(tracker_id, host)
            claimed_host[host] = indexer.id
            result.hosts += 1

        categories = [
            Category(
                id=flat.id,
                newznab=prowlarr.newznab_id(flat.id, flat.parent),
                name=flat.name,
                parent=flat.parent,
            )
            for flat in prowlarr.flatten_categories(indexer.categories)
        ]
        await self.store.replace_categories(tracker_id, categories)
        result.categories += len(categories)

    # ── Search ───────────────────────────────────────────────────────────

    async def search(self, request: SearchRequest) -> Result:
        """Query Prowlarr and annotate the results against the mirror.

        The annotation is what this adds over Prowlarr's own search page:
        "already on seedbox-nl", "cross-seed candidate".
        """
        if not request.query.strip() and not request.categories:
            raise ValueError("a search needs a query or a category")

        key = self._cache_key(request)
        cached = self._searches.get(key)
        if cached is not None and time.monotonic() - cached[0] < SEARCH_TTL:
            return cached[1]

        client = await self._client()
        try:
            indexer_ids, by_slug = await self._resolve_indexers(request.trackers)
            started = time.perf_counter()
            try:
                releases = await client.search(
                    prowlarr.SearchRequest(
                        query=request.query,
                        indexer_ids=indexer_ids,
                        categories=request.categories,
                        type=request.type,
                        limit=request.limit,
                    )
                )
            except Exception:
                metrics.prowlarr_searches.labels(outcome="error").inc()
                metrics.prowlarr_up.set(0)
                raise
            finally:
                metrics.prowlarr_search_duration.observe(time.perf_counter() - started)
        finally:
            await client.aclose()

        metrics.prowlarr_searches.labels(outcome="ok").inc()
        metrics.prowlarr_up.set(1)

        result = Result(indexers_queried=len(indexer_ids) or len(by_slug))
        by_prowlarr_id = {k.prowlarr_id: k for k in by_slug.values()}

        stamp = time.monotonic()
        for release in releases:
            self._releases[release.guid] = (stamp, release)

        for release in releases:
            tracker = by_prowlarr_id.get(release.indexer_id)
            item = Item(
                guid=release.guid,
                title=release.title,
                tracker=(
                    TrackerRef(slug=tracker.slug, name=tracker.name)
                    if tracker
                    else TrackerRef(slug=slugify(release.indexer), name=release.indexer)
                ),
                categories=[
                    Category(id=int(c.get("id") or 0), name=str(c.get("name") or ""))
                    for c in release.categories
                ],
                size=release.size,
                seeders=release.seeders,
                leechers=release.leechers,
                grabs=release.grabs,
                published_at=release.published_at,
                infohash=release.infohash.lower(),
                info_url=release.info_url,
                flags=release.indexer_flags,
                downloadable=bool(release.download_url or release.magnet_url),
            )
            item.local = await self._annotate(release)
            result.items.append(item)

        self._searches[key] = (stamp, result)
        self._prune_caches(stamp)
        return result

    async def _annotate(self, release: prowlarr.Release) -> LocalInfo:
        """Mark a release already present, or whose content looks like
        something already seeded from another tracker."""
        info = LocalInfo()
        if release.infohash:
            info.present_on = await self.store.cross_seed_instances(release.infohash.lower())
        if info.present_on or release.size <= 0:
            return info

        # Same content, different infohash: exact size, then a normalised
        # name comparison. This is a prompt for the operator, never an
        # automatic action — getting it wrong re-downloads terabytes.
        want = normalise_release(release.title)
        for torrent in await self.store.find_by_size(release.size):
            if normalise_release(torrent.name) == want:
                info.cross_seed_candidate = True
                info.candidate_on.append(torrent.instance)
        return info

    async def _resolve_indexers(self, slugs: list[str]) -> tuple[list[int], dict[str, Tracker]]:
        trackers = await self.store.list_trackers()
        by_slug = {k.slug: k for k in trackers if k.prowlarr_id}
        ids = [by_slug[s].prowlarr_id for s in slugs if s in by_slug]
        return ids, by_slug

    def release(self, guid: str) -> prowlarr.Release | None:
        """Resolve a guid from a recent search.

        This is how a grab finds the download URL without that URL ever
        reaching the browser: it embeds the tracker passkey.
        """
        hit = self._releases.get(guid)
        if hit is None or time.monotonic() - hit[0] > RELEASE_TTL:
            return None
        return hit[1]

    async def download(self, release: prowlarr.Release) -> bytes:
        client = await self._client()
        try:
            return await client.download(release.download_url)
        finally:
            await client.aclose()

    @staticmethod
    def _cache_key(request: SearchRequest) -> str:
        return "|".join(
            [
                request.query.strip().lower(),
                ",".join(sorted(request.trackers)),
                ",".join(str(c) for c in sorted(request.categories)),
                request.type,
                str(request.limit),
            ]
        )

    def _prune_caches(self, stamp: float) -> None:
        for key, (at, _) in list(self._searches.items()):
            if stamp - at > SEARCH_TTL:
                del self._searches[key]
        for guid, (at, _) in list(self._releases.items()):
            if stamp - at > RELEASE_TTL:
                del self._releases[guid]
