"""Prowlarr sync and search annotation.

The sync's defining property is per-indexer isolation: one tracker Prowlarr
cannot describe must not cost you every tracker listed after it. That was a
real bug — a whole sync silently stopping at the first bad indexer — and
most of these tests exist to keep it fixed.
"""

from __future__ import annotations

import httpx
import pytest

from tm import prowlarr
from tm.indexer import (
    NotConfiguredError,
    SearchRequest,
    Service,
    indexer_hosts,
    slug_for,
    slugify,
)
from tm.models import Torrent
from tm.store import ProwlarrConfig, Store


def indexer(
    ident: int,
    name: str,
    *,
    definition: str = "",
    urls: list[str] | None = None,
    categories: list[dict] | None = None,
    protocol: str = "torrent",
) -> dict:
    return {
        "id": ident,
        "name": name,
        "definitionName": definition or name,
        "protocol": protocol,
        "enable": True,
        "indexerUrls": urls if urls is not None else [f"https://{name.lower()}.example/"],
        "capabilities": {"categories": categories or []},
        "fields": [],
    }


class FakeProwlarr:
    """Answers the two endpoints the service uses."""

    def __init__(
        self,
        indexers: list[dict],
        releases: list[dict] | None = None,
        status: list[dict] | None = None,
    ) -> None:
        self.indexers = indexers
        self.releases = releases or []
        #: None answers 500, as an older or broken Prowlarr might.
        self.status: list[dict] | None = status if status is not None else []
        self.requests: list[httpx.Request] = []

    def transport(self) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            path = request.url.path
            if path.endswith("/health"):
                return httpx.Response(200, json=[])
            if path.endswith("/indexer"):
                return httpx.Response(200, json=self.indexers)
            if path.endswith("/indexerstatus"):
                if self.status is None:
                    return httpx.Response(500, text="boom")
                return httpx.Response(200, json=self.status)
            if path.endswith("/search"):
                return httpx.Response(200, json=self.releases)
            return httpx.Response(404, text="nope")

        return httpx.MockTransport(handle)


@pytest.fixture
async def configured(store: Store):
    await store.set_prowlarr(ProwlarrConfig(base_url="http://prowlarr.test", api_key="k"))
    return store


def patched(service: Service, fake: FakeProwlarr, monkeypatch) -> None:
    """Point the service's client factory at the fake."""

    async def build() -> prowlarr.Client:
        return prowlarr.Client(
            prowlarr.Config(base_url="http://prowlarr.test", api_key="k"),
            transport=fake.transport(),
        )

    monkeypatch.setattr(service, "_client", build)


# ── Slugs ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "slug"),
    [
        ("Example HD", "example-hd"),
        ("Example.HD", "example-hd"),
        ("  Example  HD  ", "example-hd"),
        ("EXAMPLE-HD", "example-hd"),
        ("---", ""),
        ("", ""),
    ],
)
def test_slugify(raw: str, slug: str) -> None:
    assert slugify(raw) == slug


def test_definition_name_is_preferred() -> None:
    """It survives a tracker rebranding, which keeps its policy attached."""
    idx = prowlarr.Indexer(id=1, name="New Brand", definition_name="OldBrand")
    assert slug_for(idx) == "oldbrand"


def test_the_display_name_is_the_fallback() -> None:
    assert slug_for(prowlarr.Indexer(id=1, name="Only Name")) == "only-name"


def test_indexer_hosts_dedupes_and_normalises() -> None:
    idx = prowlarr.Indexer(
        id=1,
        name="X",
        indexer_urls=["https://X.example:443/", "https://x.example/other"],
        fields={"baseUrl": "https://x.example/"},
    )
    assert indexer_hosts(idx) == ["x.example"]


# ── Not configured ───────────────────────────────────────────────────────


async def test_search_without_prowlarr_is_not_configured(store: Store) -> None:
    with pytest.raises(NotConfiguredError):
        await Service(store).search(SearchRequest(query="x"))


async def test_a_disabled_prowlarr_is_not_configured(store: Store) -> None:
    await store.set_prowlarr(ProwlarrConfig(base_url="http://p.test", api_key="k", enabled=False))
    with pytest.raises(NotConfiguredError):
        await Service(store).sync()


async def test_an_unreadable_key_says_so(store: Store) -> None:
    await store.set_prowlarr(ProwlarrConfig(base_url="http://p.test", api_key="k"))
    await store.execute("UPDATE prowlarr SET api_key_enc = ? WHERE id = 1", (b"garbage",))
    with pytest.raises(NotConfiguredError, match="cannot be read"):
        await Service(store).sync()


# ── Sync ─────────────────────────────────────────────────────────────────


async def test_sync_creates_trackers_hosts_and_categories(configured: Store, monkeypatch) -> None:
    fake = FakeProwlarr(
        [
            indexer(
                1,
                "Example HD",
                urls=["https://hd.example/"],
                categories=[
                    {
                        "id": 2000,
                        "name": "Movies",
                        "subCategories": [{"id": 2040, "name": "Movies/HD"}],
                    }
                ],
            )
        ]
    )
    service = Service(configured)
    patched(service, fake, monkeypatch)

    result = await service.sync()
    assert result.ok
    assert result.indexers == 1
    assert result.trackers == 1
    assert result.hosts == 1
    assert result.categories == 2

    tracker = await configured.get_tracker("example-hd")
    assert tracker.prowlarr_synced is True
    assert tracker.hosts == ["hd.example"]
    categories = await configured.categories(tracker.id)
    assert {c.id for c in categories} == {2000, 2040}
    # The nested tracker-native id is mapped to its Newznab group.
    assert next(c for c in categories if c.id == 2040).newznab == 2000


async def test_sync_is_idempotent(configured: Store, monkeypatch) -> None:
    fake = FakeProwlarr([indexer(1, "Example HD")])
    service = Service(configured)
    patched(service, fake, monkeypatch)

    await service.sync()
    await service.sync()
    assert len(await configured.list_trackers()) == 1


async def test_usenet_indexers_are_skipped(configured: Store, monkeypatch) -> None:
    """This tool manages torrents."""
    fake = FakeProwlarr([indexer(1, "Torrent Site"), indexer(2, "Usenet Site", protocol="usenet")])
    service = Service(configured)
    patched(service, fake, monkeypatch)

    result = await service.sync()
    assert result.indexers == 1
    assert result.skipped == 1
    assert {k.slug for k in await configured.list_trackers()} == {"torrent-site"}


async def test_one_bad_indexer_does_not_stop_the_rest(configured: Store, monkeypatch) -> None:
    """The bug this guards: aborting the loop meant one malformed indexer
    silently cost you every indexer Prowlarr listed after it."""
    fake = FakeProwlarr(
        [
            indexer(1, "Good One"),
            indexer(2, "", definition=""),  # no name to derive a key from
            indexer(3, "Good Two"),
        ]
    )
    service = Service(configured)
    patched(service, fake, monkeypatch)

    result = await service.sync()
    assert result.ok is False
    assert len(result.failed) == 1
    assert {k.slug for k in await configured.list_trackers()} == {"good-one", "good-two"}


async def test_a_partial_sync_is_recorded_as_such(configured: Store, monkeypatch) -> None:
    """Settings must not show a stale "last synced" after a run that partly
    failed."""
    fake = FakeProwlarr([indexer(1, "Good"), indexer(2, "")])
    service = Service(configured)
    patched(service, fake, monkeypatch)

    await service.sync()
    cfg = await configured.get_prowlarr()
    assert cfg.last_error
    assert cfg.last_sync_at == 0


async def test_a_clean_sync_records_success(configured: Store, monkeypatch) -> None:
    fake = FakeProwlarr([indexer(1, "Good")])
    service = Service(configured)
    patched(service, fake, monkeypatch)

    await service.sync()
    cfg = await configured.get_prowlarr()
    assert cfg.last_error == ""
    assert cfg.last_sync_at > 0


async def test_colliding_slugs_are_disambiguated(configured: Store, monkeypatch) -> None:
    """A site and its API variant share a definition name. Upserting both
    would silently merge them, and whichever synced last would win."""
    fake = FakeProwlarr(
        [
            indexer(1, "Example (Site)", definition="Example"),
            indexer(2, "Example (API)", definition="Example"),
        ]
    )
    service = Service(configured)
    patched(service, fake, monkeypatch)

    result = await service.sync()
    slugs = {k.slug for k in await configured.list_trackers()}
    assert slugs == {"example", "example-2"}
    assert any("derive the key" in w for w in result.warnings)


async def test_a_contested_host_keeps_its_first_claim(configured: Store, monkeypatch) -> None:
    """Reassigning on every sync would flip thousands of torrents'
    attribution back and forth."""
    fake = FakeProwlarr(
        [
            indexer(1, "First", urls=["https://shared.example/"]),
            indexer(2, "Second", urls=["https://shared.example/"]),
        ]
    )
    service = Service(configured)
    patched(service, fake, monkeypatch)

    result = await service.sync()
    assert any("claimed by more than one" in w for w in result.warnings)
    assert (await configured.get_tracker("first")).hosts == ["shared.example"]
    assert (await configured.get_tracker("second")).hosts == []


async def test_indexers_are_processed_in_a_stable_order(configured: Store, monkeypatch) -> None:
    """ "The first claim wins" has to mean the same thing on every run;
    Prowlarr's own ordering is not guaranteed."""
    fake = FakeProwlarr(
        [
            indexer(9, "Late", urls=["https://shared.example/"]),
            indexer(2, "Early", urls=["https://shared.example/"]),
        ]
    )
    service = Service(configured)
    patched(service, fake, monkeypatch)

    await service.sync()
    assert (await configured.get_tracker("early")).hosts == ["shared.example"]


async def test_a_disappeared_indexer_does_not_delete_its_tracker(
    configured: Store, monkeypatch
) -> None:
    """A disabled indexer does not mean the torrents stopped seeding."""
    service = Service(configured)
    patched(service, FakeProwlarr([indexer(1, "Gone Soon")]), monkeypatch)
    await service.sync()

    patched(service, FakeProwlarr([]), monkeypatch)
    await service.sync()
    assert await configured.get_tracker("gone-soon")


# ── Search annotation ────────────────────────────────────────────────────


def release(**kwargs: object) -> dict:
    base: dict[str, object] = {
        "guid": "g1",
        "title": "Some.Release.2024.1080p",
        "size": 1000,
        "seeders": 10,
        "leechers": 1,
        "indexerId": 1,
        "indexer": "Example HD",
        "protocol": "torrent",
        "downloadUrl": "https://hd.example/dl/PASSKEY",
    }
    base.update(kwargs)
    return base


async def test_search_needs_a_query_or_a_category(configured: Store, monkeypatch) -> None:
    service = Service(configured)
    patched(service, FakeProwlarr([]), monkeypatch)
    with pytest.raises(ValueError, match="query or a category"):
        await service.search(SearchRequest())


async def test_usenet_results_are_filtered_out(configured: Store, monkeypatch) -> None:
    fake = FakeProwlarr([], [release(), release(guid="g2", protocol="usenet")])
    service = Service(configured)
    patched(service, fake, monkeypatch)

    result = await service.search(SearchRequest(query="Some"))
    assert [i.guid for i in result.items] == ["g1"]


async def test_the_download_url_never_leaves_the_process(configured: Store, monkeypatch) -> None:
    """It embeds the tracker passkey."""
    fake = FakeProwlarr([], [release()])
    service = Service(configured)
    patched(service, fake, monkeypatch)

    result = await service.search(SearchRequest(query="Some"))
    assert "PASSKEY" not in str(result.as_json())
    # But it is still resolvable server-side, by guid, for a grab.
    assert service.release("g1") is not None


async def test_a_present_infohash_is_annotated(configured: Store, seeded, monkeypatch) -> None:
    fake = FakeProwlarr([], [release(infoHash="AAAA1111")])
    service = Service(configured)
    patched(service, fake, monkeypatch)

    result = await service.search(SearchRequest(query="Some"))
    assert sorted(result.items[0].local.present_on) == sorted([seeded["a"].id, seeded["b"].id])


async def test_a_cross_seed_candidate_is_suggested_not_acted_on(
    configured: Store, seeded, monkeypatch
) -> None:
    """Same size, same normalised name, different infohash. Getting it wrong
    re-downloads terabytes, so it is a prompt for the operator."""
    await configured.upsert_torrents(
        seeded["a"].id,
        [
            Torrent(
                hash="eeee5555",
                name="Another Release 2023",
                size=4242,
                state="uploading",
            )
        ],
    )
    fake = FakeProwlarr([], [release(title="Another.Release.2023", size=4242)])
    service = Service(configured)
    patched(service, fake, monkeypatch)

    local = (await service.search(SearchRequest(query="Another"))).items[0].local
    assert local.cross_seed_candidate is True
    assert local.candidate_on == [seeded["a"].id]


async def test_a_size_match_alone_is_not_a_candidate(
    configured: Store, seeded, monkeypatch
) -> None:
    await configured.upsert_torrents(
        seeded["a"].id,
        [Torrent(hash="eeee5555", name="Totally Different", size=4242, state="uploading")],
    )
    fake = FakeProwlarr([], [release(title="Another.Release.2023", size=4242)])
    service = Service(configured)
    patched(service, fake, monkeypatch)

    assert (await service.search(SearchRequest(query="Another"))).items[
        0
    ].local.cross_seed_candidate is False


async def test_results_are_cached_between_identical_searches(
    configured: Store, monkeypatch
) -> None:
    """Paging and re-sorting in the UI must not re-hit trackers."""
    fake = FakeProwlarr([], [release()])
    service = Service(configured)
    patched(service, fake, monkeypatch)

    await service.search(SearchRequest(query="Some"))
    await service.search(SearchRequest(query="Some"))
    assert len([r for r in fake.requests if r.url.path.endswith("/search")]) == 1


# ── Indexer health ───────────────────────────────────────────────────────


async def test_sync_records_when_a_failing_indexer_started_failing(
    configured: Store, monkeypatch
) -> None:
    fake = FakeProwlarr(
        [indexer(1, "Alpha"), indexer(2, "Beta")],
        status=[{"indexerId": 2, "initialFailure": "2026-11-28T21:38:49Z"}],
    )
    service = Service(configured)
    patched(service, fake, monkeypatch)
    await service.sync()

    by_name = {k.name: k for k in await configured.list_trackers()}
    assert by_name["Alpha"].failing_since == 0
    assert by_name["Beta"].failing_since == 1795901929

    fake.status = []
    await service.sync()
    assert all(k.failing_since == 0 for k in await configured.list_trackers())


async def test_unreadable_indexer_status_does_not_fail_the_sync(
    configured: Store, monkeypatch
) -> None:
    fake = FakeProwlarr([indexer(1, "Alpha")], status=None)
    service = Service(configured)
    patched(service, fake, monkeypatch)
    result = await service.sync()

    assert result.ok
    assert [k.name for k in await configured.list_trackers()] == ["Alpha"]
