"""Tracker health: probing each site and announce host, and the uptime."""

from __future__ import annotations

import time
from datetime import timedelta

import httpx

from tm.config import Health
from tm.health import TrackerHealthProbe
from tm.models import TorrentRef, TorrentTracker, Tracker
from tm.store import Store
from tm.store.health import STRIP_HOURS, origin


def test_origin_drops_the_path_that_carries_the_passkey() -> None:
    assert origin("https://Tracker.HD.example/SECRET/announce") == "https://tracker.hd.example"
    assert origin("http://t.example:8080/a?passkey=x") == "http://t.example:8080"
    assert origin("https://t.example:443/") == "https://t.example"
    assert origin("udp://t.example:1337/announce") == ""
    assert origin("not a url") == ""


async def _trackers(store: Store, seeded) -> None:
    await store.upsert_tracker(
        Tracker(slug="hd", name="Example HD", site_url="https://hd.example/")
    )
    await store.set_torrent_trackers(
        TorrentRef(instance=seeded["a"].id, hash="aaaa1111"),
        [
            TorrentTracker(
                url="https://tracker.hd.example/SECRET/announce", host="tracker.hd.example"
            )
        ],
    )


async def test_the_site_and_each_announce_host_are_targets(store: Store, seeded) -> None:
    await _trackers(store, seeded)
    hd = (await store.get_tracker("hd")).id
    assert await store.health_targets() == [
        (hd, "announce", "https://tracker.hd.example"),
        (hd, "site", "https://hd.example"),
    ]


def _transport(seen: list[httpx.Request]) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "tracker.hd.example":
            raise httpx.ConnectError("[Errno -2] Name or service not known")
        return httpx.Response(403)

    return httpx.MockTransport(handle)


async def test_a_round_records_who_answered(store: Store, seeded) -> None:
    await _trackers(store, seeded)
    seen: list[httpx.Request] = []
    worker = TrackerHealthProbe(store, Health(), transport=_transport(seen))
    probes = await worker.once()

    assert {str(r.url) for r in seen} == {"https://hd.example/", "https://tracker.hd.example/"}
    assert all("SECRET" not in str(r.url) for r in seen), "never the announce path"
    by_kind = {p[1]: p for p in probes}
    assert by_kind["site"][4] is True and by_kind["site"][5] == 403, "a challenge is an answer"
    assert by_kind["announce"][4] is False and by_kind["announce"][7] == "DNS: name not found"

    [hd] = await store.tracker_health(int(time.time()))
    site, announce = hd.targets
    assert (site.kind, site.up, site.uptime_24h) == ("site", True, 1.0)
    assert (announce.kind, announce.up, announce.uptime_24h) == ("announce", False, 0.0)
    assert len(site.hours) == STRIP_HOURS
    assert site.hours[-1].probes == 1 and site.hours[0].probes == 0


def test_dns_failures_read_plainly() -> None:
    from tm.health import _reason

    assert _reason(httpx.ConnectError("[Errno -3] Temporary failure in name resolution")) == (
        "DNS: no answer"
    )


async def test_a_5xx_is_down(store: Store, seeded) -> None:
    await _trackers(store, seeded)
    worker = TrackerHealthProbe(
        store, Health(), transport=httpx.MockTransport(lambda r: httpx.Response(521))
    )
    probes = await worker.once()
    assert {(p[4], p[7]) for p in probes} == {(False, "HTTP 521")}


async def test_old_probes_are_dropped(store: Store, seeded) -> None:
    await _trackers(store, seeded)
    hd = (await store.get_tracker("hd")).id
    old = int(time.time()) - 100 * 86400
    await store.record_probes([(hd, "site", "https://hd.example", old, True, 200, 5, "")], before=0)
    worker = TrackerHealthProbe(
        store,
        Health(retain=timedelta(days=90)),
        transport=httpx.MockTransport(lambda r: httpx.Response(200)),
    )
    await worker.once()
    assert await store.fetch_value("SELECT COUNT(*) FROM tracker_probes WHERE at = ?", (old,)) == 0


async def test_the_api(client: httpx.AsyncClient) -> None:
    body = (await client.get("/api/v1/trackers/health")).json()
    assert body["items"] == []
    assert (await client.post("/api/v1/trackers/health/run")).status_code == 422, "off in tests"
