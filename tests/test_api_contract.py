"""The response shapes the unchanged frontend actually reads.

The frontend was carried over from the Go build untouched, which makes it
the specification: every `data.foo.bar` it dereferences is a field the API
has to provide. Nothing else checks that — a missing key is not a type
error in either language, and the symptom is a TypeError in the browser
long after the handler returned 200.

These tests read the field names *out of the frontend source* rather than
restating them, so a new dereference is covered the moment it is written.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import httpx
import pytest

from tm.models import TorrentRef
from tm.qbit import Pool
from tm.store import Store

WEB = Path(__file__).resolve().parent.parent / "tm" / "web" / "js"


def dereferences(module: str, root: str = "data") -> set[str]:
    """Every `root.a.b` path the module dereferences, as dotted strings.

    Only paths of depth two or more matter: a bare `data.foo` that is
    missing yields `undefined`, which the frontend guards with `|| {}` in
    most places, but `data.foo.bar` on a missing `foo` throws.
    """
    source = (WEB / module).read_text()
    found = set()
    for match in re.finditer(rf"\b{root}\.(\w+)\.(\w+)", source):
        found.add(f"{match.group(1)}.{match.group(2)}")
    return found


def resolve(payload: Any, path: str) -> tuple[bool, Any]:
    current = payload
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return False, None
        current = current[part]
    return True, current


# ── Overview ─────────────────────────────────────────────────────────────


async def test_overview_provides_every_field_the_dashboard_reads(
    client: httpx.AsyncClient, seeded
) -> None:
    """A missing key here is a TypeError in the browser and a 200 in the
    log, which is the worst possible combination to debug."""
    response = await client.get("/api/v1/overview")
    assert response.status_code == 200
    payload = response.json()

    missing = [p for p in sorted(dereferences("overview.js")) if not resolve(payload, p)[0]]
    assert not missing, f"/overview is missing: {missing}"


@pytest.mark.parametrize("range_key", ["24h", "7d", "30d"])
async def test_overview_accepts_every_range_the_ui_offers(
    client: httpx.AsyncClient, range_key: str
) -> None:
    response = await client.get(f"/api/v1/overview?range={range_key}")
    assert response.status_code == 200
    assert response.json()["range"] == range_key


def test_the_ranges_match_the_frontends_own_list() -> None:
    """RANGES is declared in both places; a range the UI offers and the API
    rejects is a button that returns an error."""
    from tm.api.features import RANGES

    source = (WEB / "overview.js").read_text()
    block = re.search(r"const RANGES = \[(.*?)\n\];", source, re.S)
    assert block, "RANGES not found in overview.js"
    frontend = set(re.findall(r"key:\s*'([^']+)'", block.group(1)))
    assert frontend == set(RANGES), f"UI offers {frontend}, API accepts {set(RANGES)}"


async def test_an_unknown_range_is_rejected_not_silently_defaulted(
    client: httpx.AsyncClient,
) -> None:
    response = await client.get("/api/v1/overview?range=decade")
    assert response.status_code == 422


async def test_the_series_is_cumulative_and_client_differenceable(
    client: httpx.AsyncClient, store: Store, seeded
) -> None:
    """The client differences consecutive points for per-hour throughput, so
    the points have to carry `t`, `uploaded` and `downloaded` and be ordered."""
    await store.write_rollups()
    payload = (await client.get("/api/v1/overview")).json()
    for point in payload["series"]:
        assert "t" in point
        assert "uploaded" in point
        assert "downloaded" in point
    times = [p["t"] for p in payload["series"]]
    assert times == sorted(times)


async def test_poll_health_reports_never_polled_as_minus_one(
    client: httpx.AsyncClient, seeded
) -> None:
    """The dashboard distinguishes "stale" from "never ran at all"."""
    payload = (await client.get("/api/v1/overview")).json()
    assert payload["poll"]["stalest_success_age_seconds"] == -1
    assert payload["poll"]["instances_enabled"] == 2


async def test_prowlarr_is_reported_as_unconfigured_not_absent(
    client: httpx.AsyncClient,
) -> None:
    """`prowlarrSummary` reads `p.configured` unconditionally."""
    payload = (await client.get("/api/v1/overview")).json()
    assert payload["prowlarr"]["configured"] is False
    assert "indexers" in payload["prowlarr"]


# ── Settings ─────────────────────────────────────────────────────────────


def settings_reads(function: str, variable: str) -> set[str]:
    """The fields one settings.js render function reads off its argument."""
    source = (WEB / "settings.js").read_text()
    body = re.search(rf"function {function}\([^)]*\)\s*\{{(.*?)\n\}}", source, re.S)
    assert body, f"{function} not found in settings.js"
    return set(re.findall(rf"{variable}\.(\w+)", body.group(1)))


async def test_prowlarr_unconfigured_still_answers_what_settings_reads(
    client: httpx.AsyncClient,
) -> None:
    payload = (await client.get("/api/v1/prowlarr")).json()
    # The page branches on `configured` before touching anything else.
    assert payload["configured"] is False


async def test_a_configured_prowlarr_says_so(client: httpx.AsyncClient, store: Store) -> None:
    """Without `configured`, the settings page reads undefined and reports a
    working server as not set up."""
    from tm.store import ProwlarrConfig

    await store.set_prowlarr(ProwlarrConfig(base_url="http://p.test", api_key="k"))
    payload = (await client.get("/api/v1/prowlarr")).json()
    assert payload["configured"] is True

    missing = [f for f in sorted(settings_reads("renderProwlarr", "cfg")) if f not in payload]
    assert not missing, f"/prowlarr is missing: {missing}"


async def test_the_prowlarr_api_key_never_reaches_the_browser(
    client: httpx.AsyncClient, store: Store
) -> None:
    from tm.store import ProwlarrConfig

    await store.set_prowlarr(ProwlarrConfig(base_url="http://p.test", api_key="SECRETKEY"))
    assert "SECRETKEY" not in (await client.get("/api/v1/prowlarr")).text


# ── The header summary ───────────────────────────────────────────────────


async def test_stats_nests_the_summary_where_the_header_reads_it(
    client: httpx.AsyncClient, seeded
) -> None:
    """main.js calls renderSummary(res.stats), and renderSummary opens with
    `if (!stats) return`. A flat response renders nothing and reports no
    error at all, which is worse to find than a crash."""
    payload = (await client.get("/api/v1/stats")).json()
    assert "stats" in payload, "the summary must be nested under `stats`"

    summary = payload["stats"]
    for field in ("torrents", "size_bytes", "up_speed", "instances", "instances_up", "by_risk"):
        assert field in summary, f"renderSummary reads stats.{field}"
    assert "instances" in payload and "trackers" in payload, "the charts read both series"


# ── The torrent drawer ───────────────────────────────────────────────────


async def test_torrent_detail_is_flat_not_wrapped(client: httpx.AsyncClient, seeded) -> None:
    """detail.js reads t.name, t.size and so on straight off the response."""
    payload = (await client.get(f"/api/v1/torrents/{seeded['a'].id}/aaaa1111")).json()
    for field in ("name", "size", "state", "ratio", "instance", "hash", "tags", "save_path"):
        assert field in payload, f"the drawer reads t.{field}"
    assert "trackers" in payload


async def test_a_cross_seeded_torrent_reports_also_on(client: httpx.AsyncClient, seeded) -> None:
    """The drawer shows "on N instances" from this."""
    payload = (await client.get(f"/api/v1/torrents/{seeded['a'].id}/aaaa1111")).json()
    assert len(payload["also_on"]) == 2


async def test_the_announce_passkey_never_reaches_the_browser(
    client: httpx.AsyncClient, store: Store, seeded
) -> None:
    """Leaking one in a screenshot is enough to get an account banned."""
    from tm.models import TorrentTracker

    ref = TorrentRef(instance=seeded["a"].id, hash="aaaa1111")
    await store.set_torrent_trackers(
        ref,
        [
            TorrentTracker(
                url="https://tracker.hd.example/SUPERSECRETPASSKEY/announce",
                host="tracker.hd.example",
                status=2,
            )
        ],
    )
    response = await client.get(f"/api/v1/torrents/{seeded['a'].id}/aaaa1111")
    assert "SUPERSECRETPASSKEY" not in response.text
    # Still recognisable as the tracker it announces to.
    assert "tracker.hd.example" in response.text


async def test_history_returns_samples_not_items(
    client: httpx.AsyncClient, store: Store, seeded
) -> None:
    """The drawer falls back to `{samples: []}` on error, so that is the
    shape it expects on success too."""
    from tm.models import Torrent

    await store.write_samples(seeded["a"].id, [Torrent(hash="aaaa1111", uploaded=100)])
    payload = (
        await client.get(f"/api/v1/torrents/{seeded['a'].id}/aaaa1111/history?range=7d")
    ).json()
    assert "samples" in payload
    assert payload["samples"][0]["t"] > 0


# ── The add dialog ───────────────────────────────────────────────────────


async def test_instance_preferences_is_composed_not_the_raw_payload(
    client: httpx.AsyncClient, store: Store, monkeypatch
) -> None:
    """actions.js reads prefs.categories, which is not in qBittorrent's own
    preferences payload — it is a separate call."""
    from tests.fake_qbit import FakeQbit
    from tm.models import Instance

    fake = FakeQbit()
    created = await store.create_instance(
        Instance(name="box", base_url="http://qb.test:8080", username="u", password="p")
    )
    deps = client._transport.app.state.deps  # type: ignore[attr-defined]
    deps.clients = Pool(transport=fake.transport())

    payload = (await client.get(f"/api/v1/instances/{created.id}/preferences")).json()
    for field in ("save_path", "categories", "tags", "allowed_paths"):
        assert field in payload, f"the add dialog reads prefs.{field}"
    assert isinstance(payload["categories"], dict)


# ── The upload editor ────────────────────────────────────────────────────


async def test_upload_rules_travel_with_their_defaults(client: httpx.AsyncClient, seeded) -> None:
    """upload.js reads loaded.template and loaded.defaults; the editor shows
    what a blank field will actually produce."""
    payload = (await client.get("/api/v1/trackers/hd/upload")).json()
    assert "template" in payload
    assert "defaults" in payload
    assert payload["defaults"]["title_format"]
    assert payload["defaults"]["description"]


async def test_the_upload_rules_shape_is_the_same_on_get_and_put(
    client: httpx.AsyncClient, seeded
) -> None:
    """A path whose GET and PUT disagree on shape is a trap."""
    put = await client.put("/api/v1/trackers/hd/upload", json={"source_flag": "HDX"})
    assert set(put.json()) == set((await client.get("/api/v1/trackers/hd/upload")).json())


# ── The tracker panel ────────────────────────────────────────────────────


async def test_tracker_usage_carries_tags_per_category(
    client: httpx.AsyncClient, store: Store, seeded
) -> None:
    """usageColumn reads u.tags.length and maps over it; a missing `tags`
    throws while rendering the panel."""
    from tm.models import TorrentTracker

    await store.set_torrent_trackers(
        TorrentRef(instance=seeded["a"].id, hash="aaaa1111"),
        [TorrentTracker(url="https://tracker.hd.example/x", host="tracker.hd.example", status=2)],
    )
    rows = (await client.get("/api/v1/trackers/hd/usage")).json()["items"]
    assert rows, "the tracker holds a torrent, so usage should not be empty"
    for row in rows:
        for field in ("category", "torrents", "size_bytes", "tags"):
            assert field in row, f"usageColumn reads u.{field}"
        assert isinstance(row["tags"], list)
    assert any(t["tag"] == "keep" for r in rows for t in r["tags"])


# ── Content groups ───────────────────────────────────────────────────────


async def test_group_detail_serialises_attribution_pending(
    client: httpx.AsyncClient, store: Store, seeded
) -> None:
    """renderPanel reads group.attribution_pending. A plain Python property
    never reaches the JSON."""
    from tm.models import CONTENT_OK, Content

    for infohash in ("bbbb2222", "cccc3333"):
        await store.save_content(
            Content(infohash=infohash, status=CONTENT_OK, algo=1, layout_key="L1", loose_key="S")
        )
    payload = (await client.get("/api/v1/content/groups/L1")).json()
    for field in (
        "attribution_pending",
        "unattributed",
        "on",
        "missing_from",
        "torrents",
        "related",
    ):
        assert field in payload, f"renderPanel reads group.{field}"
    assert payload["attribution_pending"] is True


# ── The other views ──────────────────────────────────────────────────────


async def test_content_scan_provides_what_the_banner_reads(
    client: httpx.AsyncClient,
) -> None:
    payload = (await client.get("/api/v1/content/scan")).json()
    missing = [p for p in sorted(dereferences("content.js", "scan")) if not resolve(payload, p)[0]]
    assert not missing, f"/content/scan is missing: {missing}"
    for key in ("paused", "pending", "scanned", "groups"):
        assert key in payload


async def test_torrent_list_envelope(client: httpx.AsyncClient, seeded) -> None:
    payload = (await client.get("/api/v1/torrents")).json()
    for key in ("items", "total", "revision"):
        assert key in payload
    # `next_cursor` is omitted when there is no next page, which is what
    # the Go envelope did; table.js tests it for truthiness either way.
    assert "next_cursor" not in payload

    page = (await client.get("/api/v1/torrents?limit=2")).json()
    assert page["next_cursor"], "a truncated page must say how to continue"


async def test_content_groups_envelope(client: httpx.AsyncClient) -> None:
    payload = (await client.get("/api/v1/content/groups")).json()
    for key in ("items", "total", "revision"):
        assert key in payload
    assert "next_cursor" not in payload


# ── The surface as a whole ───────────────────────────────────────────────


def test_every_path_the_frontend_calls_is_registered() -> None:
    """The shape bugs above were all found one page at a time. This catches
    the blunter version — a path the UI calls that nothing serves — across
    the whole surface at once, including the verb, because a GET on a
    PUT-only path 404s just as thoroughly as a missing route.
    """
    from tm.api import crossseed, features, library
    from tm.api.routes import public, read, write

    # api.upload is a multipart POST: the one that went missing unnoticed.
    verbs = {
        "get": "GET",
        "post": "POST",
        "put": "PUT",
        "del": "DELETE",
        "patch": "PATCH",
        "upload": "POST",
    }

    registered = {
        (method, re.sub(r"\{[^}]*\}", "{}", route.path).removeprefix("/api/v1"))
        for router in (
            public,
            read,
            write,
            features.read,
            features.write,
            library.read,
            library.write,
            crossseed.read,
            crossseed.write,
        )
        for route in router.routes
        for method in route.methods
    }

    called = {
        (verbs[m.group(1)], "/" + re.sub(r"\$\{[^}]*\}", "{}", m.group(2)).strip("/"))
        for module in sorted(WEB.glob("*.js"))
        for m in re.finditer(
            r"api\.(get|post|put|del|patch|upload)\(\s*[`'\"]([^`'\"]+)", module.read_text()
        )
    }
    assert called, "no API calls found in the frontend; the extraction regex has rotted"

    missing = sorted(call for call in called if call not in registered)
    assert not missing, f"the frontend calls paths nothing serves: {missing}"


# ── Things the Go build got right and the port had not ───────────────────


async def test_a_bad_body_does_not_echo_what_was_sent(client: httpx.AsyncClient) -> None:
    """FastAPI's own validation handler returns a `detail` list containing
    the offending input. On auth/login that puts the submitted password in
    the response body — and in anything that logs responses.
    """
    response = await client.post(
        "/api/v1/auth/login", json={"password": "hunter2-secret", "extra": 1}
    )
    assert "hunter2-secret" not in response.text
    assert "detail" not in response.json(), "the error envelope, not FastAPI's shape"


async def test_validation_failures_use_the_error_envelope(client: httpx.AsyncClient) -> None:
    body = (await client.post("/api/v1/torrents/actions", json={"nonsense": True})).json()
    assert set(body) == {"error"}
    assert body["error"]["code"] == "validation"
    assert "request_id" in body["error"]["details"]


async def test_a_login_missing_a_field_is_not_a_different_answer(
    client: httpx.AsyncClient,
) -> None:
    """Answering 422 for a missing password and 401 for a wrong one tells
    an attacker which half they got right."""
    missing = await client.post("/api/v1/auth/login", json={"username": "admin"})
    wrong = await client.post("/api/v1/auth/login", json={"username": "admin", "password": "nope"})
    assert missing.status_code == wrong.status_code == 401


@pytest.mark.parametrize(
    ("raw", "seconds"),
    [
        ("24h", 86400),
        ("7d", 604800),
        ("30d", 2592000),
        ("4w", 2419200),
        ("72h", 259200),
        ("", 86400),
    ],
)
def test_the_range_parser_takes_any_count_and_unit(raw: str, seconds: int) -> None:
    """The dashboard offers three ranges; the API accepts any of them, as
    the Go build did. A fixed table silently rejects `4w` from a script."""
    from tm.api.features import range_seconds

    assert range_seconds(raw) == seconds


@pytest.mark.parametrize("raw", ["nope", "0d", "-1d", "7y", "d", "7"])
def test_the_range_parser_rejects_the_rest(raw: str) -> None:
    from tm.api.errors import ValidationError
    from tm.api.features import range_seconds

    with pytest.raises(ValidationError):
        range_seconds(raw)


async def test_scan_status_carries_what_the_banner_reads(client: httpx.AsyncClient) -> None:
    """content.js reads scan.enabled and scan.eta_seconds; neither is
    stored state, so only the API layer can supply them."""
    payload = (await client.get("/api/v1/content/scan")).json()
    for field in ("enabled", "eta_seconds", "paused", "pending", "scanned", "groups"):
        assert field in payload, f"content.js reads scan.{field}"


def test_every_path_login_html_calls_is_registered() -> None:
    """login.html is not an ES module and so is not in the js/ sweep, but
    it calls the API twice — and one of those decides whether a fresh
    install is told to run `tm user set-password`."""
    from tm.api.routes import public

    registered = {
        re.sub(r"\{[^}]*\}", "{}", route.path).removeprefix("/api/v1") for route in public.routes
    }
    html = (WEB.parent / "login.html").read_text()
    called = {"/" + m.group(1) for m in re.finditer(r"fetch\('api/v1/([^']+)'", html)}
    assert called, "no API calls found in login.html"
    assert not (called - registered), f"login.html calls {called - registered}"


async def test_auth_status_uses_the_key_login_html_reads(client: httpx.AsyncClient) -> None:
    """A fresh install shows "no account configured yet" only if this key
    matches: `s.account_configured === false` reads undefined under any
    other name, and undefined is not false, so the hint never appears and
    the operator sees a form no password can satisfy."""
    html = (WEB.parent / "login.html").read_text()
    keys = set(re.findall(r"\bs\.(\w+)", html))
    assert keys, "login.html no longer dereferences the status response"
    payload = (await client.get("/api/v1/auth/status")).json()
    assert not (keys - set(payload)), f"/auth/status is missing {keys - set(payload)}"


def test_tracker_series_are_named_and_skip_unknown_ids() -> None:
    from tm.api.features import tracker_upload_series
    from tm.models import Tracker
    from tm.store import RollupPoint

    trackers = [Tracker(id=1, slug="alpha", name="Alpha"), Tracker(id=2, slug="beta", name="Beta")]
    points = [
        RollupPoint(hour=3600, scope_id=1, uploaded=10),
        RollupPoint(hour=7200, scope_id=1, uploaded=25),
        RollupPoint(hour=3600, scope_id=2, uploaded=5),
        RollupPoint(hour=3600, scope_id=9, uploaded=99),
    ]

    series = tracker_upload_series(trackers, points)

    assert series == [
        {
            "slug": "alpha",
            "name": "Alpha",
            "points": [{"t": 3600, "uploaded": 10}, {"t": 7200, "uploaded": 25}],
        },
        {"slug": "beta", "name": "Beta", "points": [{"t": 3600, "uploaded": 5}]},
    ]
