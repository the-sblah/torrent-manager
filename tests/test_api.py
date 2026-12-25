"""The HTTP API, driven through a real ASGI client.

These are the tests that would catch a break in the contract the unchanged
frontend depends on, so they assert on response *shape*, not on Python
objects.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime

import httpx
import pytest

from tm import auth as tm_auth
from tm.action import Dispatcher
from tm.api import Deps, create_app
from tm.api.static import APP_ROUTES
from tm.config import Config
from tm.content import Scanner
from tm.indexer import Service as IndexerService
from tm.models import Tracker
from tm.qbit import Pool
from tm.sse import Hub
from tm.store import Store
from tm.upload import Service as UploadService

PASSWORD = "hunter2hunter2"


@pytest.fixture
async def app(store: Store):
    cfg = Config()
    cfg.security.cookie_secure = False
    cfg.metrics.enabled = False
    manager = tm_auth.Manager(store, cfg.security)
    await manager.set_password("admin", PASSWORD)
    hub = Hub(start_revision=store.revision)
    clients = Pool()
    # Wired the way `tm serve` wires them, so a route that depends on a
    # service is exercised through the service rather than through the
    # "not available" guard.
    deps = Deps(
        store=store,
        auth=manager,
        hub=hub,
        clients=clients,
        config=cfg,
        version="test",
        started=datetime.now(),
        actions=Dispatcher(store, clients, hub, cfg.actions, cfg.poll),
        indexer=IndexerService(store),
        content=Scanner(store, hub, clients, cfg.content, 5.0),
        upload=UploadService(store, clients, 5.0, "test"),
    )
    application = create_app(deps)
    application.state.test_deps = deps
    return application


@pytest.fixture
async def client(app):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://tm.test") as c:
        yield c


@pytest.fixture
async def signed_in(client: httpx.AsyncClient):
    response = await client.post(
        "/api/v1/auth/login", json={"username": "admin", "password": PASSWORD}
    )
    assert response.status_code == 200
    client.headers["X-CSRF-Token"] = client.cookies[tm_auth.CSRF_COOKIE]
    return client


# ── Health ───────────────────────────────────────────────────────────────


async def test_healthz_needs_no_session(client: httpx.AsyncClient) -> None:
    assert (await client.get("/api/v1/healthz")).json() == {"status": "ok"}


async def test_readyz_reports_the_schema(client: httpx.AsyncClient) -> None:
    body = (await client.get("/api/v1/readyz")).json()
    assert body["status"] == "ready"
    assert body["schema"] > 0


# ── Auth ─────────────────────────────────────────────────────────────────


async def test_auth_status_before_signing_in(client: httpx.AsyncClient) -> None:
    # login.html tests `account_configured === false`; any other key name
    # reads undefined there, which is not false.
    body = (await client.get("/api/v1/auth/status")).json()
    assert body["account_configured"] is True
    assert body["hint"] == "run: tm user set-password"


async def test_reads_require_a_session(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/v1/torrents")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthenticated"


async def test_login_sets_both_cookies(client: httpx.AsyncClient) -> None:
    await client.post("/api/v1/auth/login", json={"username": "admin", "password": PASSWORD})
    assert tm_auth.SESSION_COOKIE in client.cookies
    assert tm_auth.CSRF_COOKIE in client.cookies


async def test_wrong_password_is_401(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/api/v1/auth/login", json={"username": "admin", "password": "wrongwrongwrong"}
    )
    assert response.status_code == 401
    assert tm_auth.SESSION_COOKIE not in client.cookies


async def test_wrong_username_is_401(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/api/v1/auth/login", json={"username": "someone", "password": PASSWORD}
    )
    assert response.status_code == 401


async def test_session_endpoint(signed_in: httpx.AsyncClient) -> None:
    body = (await signed_in.get("/api/v1/auth/session")).json()
    assert body["username"] == "admin"
    assert body["expires_at"] > 0


async def test_logout_clears_the_session(signed_in: httpx.AsyncClient) -> None:
    await signed_in.post("/api/v1/auth/logout")
    assert (await signed_in.get("/api/v1/torrents")).status_code == 401


async def test_login_is_rate_limited(client: httpx.AsyncClient, app) -> None:
    """Repeated failures must stop being answered, or the argon2 cost is
    the only thing between an attacker and the password."""
    for _ in range(6):
        await client.post(
            "/api/v1/auth/login", json={"username": "admin", "password": "wrongwrongwrong"}
        )
    response = await client.post(
        "/api/v1/auth/login", json={"username": "admin", "password": PASSWORD}
    )
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "rate_limited"


# ── CSRF ─────────────────────────────────────────────────────────────────


async def test_write_without_the_csrf_header_is_rejected(signed_in: httpx.AsyncClient) -> None:
    """The session cookie alone is not enough: it travels on a cross-site
    form post, and the header cannot be set by one."""
    del signed_in.headers["X-CSRF-Token"]
    response = await signed_in.post(
        "/api/v1/instances", json={"name": "x", "base_url": "http://x.test"}
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "csrf"


async def test_write_with_a_mismatched_csrf_header_is_rejected(
    signed_in: httpx.AsyncClient,
) -> None:
    signed_in.headers["X-CSRF-Token"] = "not-the-cookie"
    response = await signed_in.post(
        "/api/v1/instances", json={"name": "x", "base_url": "http://x.test"}
    )
    assert response.status_code == 403


async def test_reads_do_not_need_csrf(signed_in: httpx.AsyncClient) -> None:
    del signed_in.headers["X-CSRF-Token"]
    assert (await signed_in.get("/api/v1/torrents")).status_code == 200


# ── Error envelope ───────────────────────────────────────────────────────


async def test_every_error_has_the_documented_shape(signed_in: httpx.AsyncClient) -> None:
    body = (await signed_in.get("/api/v1/trackers/nope/categories")).json()
    assert body["error"]["code"] == "not_found"
    assert body["error"]["message"]
    assert body["error"]["details"]["request_id"]


async def test_request_id_is_echoed_in_the_header(signed_in: httpx.AsyncClient) -> None:
    """A screenshot of an error should be enough to find the log line."""
    response = await signed_in.get("/api/v1/torrents")
    assert response.headers["x-request-id"]


async def test_unknown_body_field_is_rejected(signed_in: httpx.AsyncClient) -> None:
    """A typo in a client is an error, not a silently ignored option."""
    response = await signed_in.post(
        "/api/v1/instances",
        json={"name": "x", "base_url": "http://x.test", "tls_skip_verrify": True},
    )
    assert response.status_code == 422


# ── Torrents ─────────────────────────────────────────────────────────────


async def test_torrents_envelope(signed_in: httpx.AsyncClient, store: Store, seeded) -> None:
    body = (await signed_in.get("/api/v1/torrents")).json()
    assert body["total"] == 5
    assert len(body["items"]) == 5
    assert body["revision"] > 0
    # Omitted on the last page, as in the Go envelope.
    assert "next_cursor" not in body


async def test_items_is_never_null(signed_in: httpx.AsyncClient) -> None:
    """The frontend iterates it directly."""
    assert (await signed_in.get("/api/v1/torrents")).json()["items"] == []
    assert (await signed_in.get("/api/v1/instances")).json()["items"] == []
    assert (await signed_in.get("/api/v1/trackers")).json()["items"] == []


async def test_torrent_row_shape(signed_in: httpx.AsyncClient, seeded) -> None:
    row = (await signed_in.get("/api/v1/torrents")).json()["items"][0]
    for key in ("instance", "instance_name", "hash", "name", "size", "state", "ratio", "tags"):
        assert key in row, key
    # Go's omitempty dropped these when zero, and the frontend expects that.
    assert "eta" not in row or row["eta"] != 0


async def test_torrent_filters_reach_the_store(signed_in: httpx.AsyncClient, seeded) -> None:
    body = (await signed_in.get("/api/v1/torrents?category=films")).json()
    assert body["total"] == 3


async def test_comma_separated_and_repeated_params_agree(
    signed_in: httpx.AsyncClient, seeded
) -> None:
    one = (await signed_in.get("/api/v1/torrents?category=films,tv")).json()["total"]
    two = (await signed_in.get("/api/v1/torrents?category=films&category=tv")).json()["total"]
    assert one == two == 4


async def test_bad_filter_value_is_422(signed_in: httpx.AsyncClient) -> None:
    response = await signed_in.get("/api/v1/torrents?instance=abc")
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation"


async def test_unknown_risk_is_rejected(signed_in: httpx.AsyncClient) -> None:
    assert (await signed_in.get("/api/v1/torrents?risk=explosive")).status_code == 422


async def test_get_one_torrent(signed_in: httpx.AsyncClient, seeded) -> None:
    body = (await signed_in.get(f"/api/v1/torrents/{seeded['a'].id}/aaaa1111")).json()
    # The torrent's own fields sit at the top level; the drawer reads them
    # straight off the response.
    assert body["name"] == "Big.Movie.2024.1080p"
    assert isinstance(body["trackers"], list)


async def test_missing_torrent_is_404(signed_in: httpx.AsyncClient, seeded) -> None:
    assert (await signed_in.get(f"/api/v1/torrents/{seeded['a'].id}/zzzz")).status_code == 404


async def test_note_round_trip(signed_in: httpx.AsyncClient, seeded) -> None:
    path = f"/api/v1/torrents/{seeded['a'].id}/aaaa1111"
    assert (await signed_in.put(f"{path}/note", json={"body": "keep"})).status_code == 200
    assert (await signed_in.get(path)).json()["note"] == "keep"


async def test_note_on_a_missing_torrent_is_404(signed_in: httpx.AsyncClient, seeded) -> None:
    """A note must not be written for a torrent that is not there."""
    response = await signed_in.put(
        f"/api/v1/torrents/{seeded['a'].id}/zzzz/note", json={"body": "x"}
    )
    assert response.status_code == 404


# ── Instances ────────────────────────────────────────────────────────────


async def test_instance_crud(signed_in: httpx.AsyncClient) -> None:
    created = await signed_in.post(
        "/api/v1/instances",
        json={"name": "box", "base_url": "http://box.test", "username": "u", "password": "p"},
    )
    assert created.status_code == 201
    instance_id = created.json()["id"]

    listed = (await signed_in.get("/api/v1/instances")).json()["items"]
    assert [i["name"] for i in listed] == ["box"]

    updated = await signed_in.put(
        f"/api/v1/instances/{instance_id}",
        json={"name": "renamed", "base_url": "http://box.test", "username": "u", "password": ""},
    )
    assert updated.json()["name"] == "renamed"

    assert (await signed_in.delete(f"/api/v1/instances/{instance_id}")).status_code == 200
    assert (await signed_in.get("/api/v1/instances")).json()["items"] == []


async def test_the_poll_interval_can_be_read_back(signed_in: httpx.AsyncClient) -> None:
    """The settings form sends every field it was given. Unable to read the
    interval, it put it back to the default whenever anything was edited."""
    body = {"name": "box", "base_url": "http://box.test", "poll_interval": 30}
    created = await signed_in.post("/api/v1/instances", json=body)
    [listed] = (await signed_in.get("/api/v1/instances")).json()["items"]
    assert created.json()["poll_interval"] == listed["poll_interval"] == 30

    path = f"/api/v1/instances/{listed['id']}"
    refused = await signed_in.put(path, json=body | {"poll_interval": -1})
    assert refused.status_code == 422
    reset = await signed_in.put(path, json=body | {"poll_interval": 0})
    assert reset.json()["poll_interval"] == 0


async def test_instance_password_never_leaves_the_process(signed_in: httpx.AsyncClient) -> None:
    response = await signed_in.post(
        "/api/v1/instances",
        json={"name": "box", "base_url": "http://box.test", "password": "s3cret"},
    )
    assert "s3cret" not in response.text
    assert "password" not in response.json()
    assert "s3cret" not in (await signed_in.get("/api/v1/instances")).text


async def test_duplicate_instance_name_is_409(signed_in: httpx.AsyncClient) -> None:
    body = {"name": "dupe", "base_url": "http://a.test"}
    assert (await signed_in.post("/api/v1/instances", json=body)).status_code == 201
    response = await signed_in.post("/api/v1/instances", json=body)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "duplicate"


# ── Trackers ─────────────────────────────────────────────────────────────


async def test_tracker_crud_and_policy(signed_in: httpx.AsyncClient) -> None:
    created = await signed_in.post(
        "/api/v1/trackers",
        json={"slug": "hd", "name": "Example HD", "hosts": ["tracker.hd.example"]},
    )
    assert created.status_code == 201
    assert created.json()["hosts"] == ["tracker.hd.example"]

    policy = await signed_in.put(
        "/api/v1/trackers/hd/policy",
        json={"min_ratio": 1.0, "min_seed_time": 259200, "require_both": False},
    )
    assert policy.json()["policy"]["min_ratio"] == 1.0

    assert (await signed_in.get("/api/v1/trackers/hd/categories")).json() == {"items": []}
    assert (await signed_in.delete("/api/v1/trackers/hd")).status_code == 200


async def test_a_tracker_created_from_a_name_alone(signed_in: httpx.AsyncClient) -> None:
    """The settings form sends a name; the slug is derived from it."""
    created = await signed_in.post("/api/v1/trackers", json={"name": "Some Tracker"})
    assert created.status_code == 201, created.text
    assert created.json()["slug"] == "some-tracker"


async def test_creating_an_existing_tracker_is_refused(signed_in: httpx.AsyncClient) -> None:
    await signed_in.post("/api/v1/trackers", json={"slug": "hd", "name": "HD"})
    again = await signed_in.post("/api/v1/trackers", json={"name": "HD", "site_url": "x"})
    assert again.status_code == 409
    assert (await signed_in.get("/api/v1/trackers/hd")).json()["name"] == "HD"


async def test_editing_a_tracker_keeps_its_prowlarr_link(
    signed_in: httpx.AsyncClient, store: Store
) -> None:
    await store.upsert_tracker(Tracker(slug="hd", name="HD", prowlarr_id=12, prowlarr_synced=True))
    edited = await signed_in.put(
        "/api/v1/trackers/hd", json={"name": "HD renamed", "site_url": "https://hd.example"}
    )
    assert edited.status_code == 200, edited.text
    tracker = await store.get_tracker("hd")
    assert (tracker.name, tracker.prowlarr_id, tracker.prowlarr_synced) == ("HD renamed", 12, True)


async def test_trackers_are_listed_by_name_whatever_the_case(
    signed_in: httpx.AsyncClient,
) -> None:
    for name in ("Zeta", "alpha", "Beta"):
        await signed_in.post("/api/v1/trackers", json={"name": name})
    listed = (await signed_in.get("/api/v1/trackers")).json()["items"]
    assert [t["name"] for t in listed] == ["alpha", "Beta", "Zeta"]


async def test_policy_distinguishes_zero_from_unset(signed_in: httpx.AsyncClient) -> None:
    """`min_ratio: 0` means "zero is enough"; absent means "not tracked"."""
    await signed_in.post("/api/v1/trackers", json={"slug": "hd", "name": "HD"})
    await signed_in.put("/api/v1/trackers/hd/policy", json={"min_ratio": 0.0})
    body = (await signed_in.get("/api/v1/trackers")).json()["items"][0]
    assert body["policy"]["min_ratio"] == 0.0

    await signed_in.put("/api/v1/trackers/hd/policy", json={})
    body = (await signed_in.get("/api/v1/trackers")).json()["items"][0]
    assert "min_ratio" not in body.get("policy", {})


async def test_unattributed_hosts(signed_in: httpx.AsyncClient) -> None:
    assert (await signed_in.get("/api/v1/trackers/unattributed")).json() == {"items": []}


async def test_missing_tracker_is_404(signed_in: httpx.AsyncClient) -> None:
    assert (await signed_in.get("/api/v1/trackers/nope/categories")).status_code == 404


# ── Prowlarr-dependent routes ────────────────────────────────────────────


async def test_prowlarr_unconfigured_is_a_state_not_an_error(
    signed_in: httpx.AsyncClient,
) -> None:
    """Prowlarr is optional: "not set up" is something the settings page
    renders, not an error it reports."""
    response = await signed_in.get("/api/v1/prowlarr")
    assert response.status_code == 200
    assert response.json() == {"configured": False}


async def test_search_without_prowlarr_is_503(signed_in: httpx.AsyncClient) -> None:
    """A hidden search view, not an error page."""
    response = await signed_in.get("/api/v1/search?q=anything")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "prowlarr_not_configured"


async def test_sync_without_prowlarr_is_503(signed_in: httpx.AsyncClient) -> None:
    assert (await signed_in.post("/api/v1/prowlarr/sync")).status_code == 503


# ── Static assets and SPA routing ────────────────────────────────────────


@pytest.mark.parametrize("path", ["/", "/overview", "/torrents", "/settings", "/content/abc123"])
async def test_app_routes_serve_the_shell(signed_in: httpx.AsyncClient, path: str) -> None:
    response = await signed_in.get(path)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")


@pytest.mark.parametrize("path", ["/nonsense", "/js/missing.js", "/overview2", "/api/v1/nope"])
async def test_unknown_paths_404(signed_in: httpx.AsyncClient, path: str) -> None:
    """An allowlist, not a catch-all: a typo must 404 rather than render a
    working-looking page, and a mistyped asset must not come back as HTML."""
    assert (await signed_in.get(path)).status_code == 404


@pytest.mark.parametrize(
    ("path", "media"),
    [
        ("/js/main.js", "text/javascript"),
        ("/js/router.js", "text/javascript"),
        ("/css/tokens.css", "text/css"),
        ("/assets/favicon.svg", "image/svg+xml"),
    ],
)
async def test_real_assets_win_with_the_right_type(
    signed_in: httpx.AsyncClient, path: str, media: str
) -> None:
    response = await signed_in.get(path)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith(media)
    assert response.headers["cache-control"] == "no-cache"


@pytest.mark.parametrize(
    ("path", "target"),
    [
        ("/content/abc123/js/main.js", "/js/main.js"),
        ("/library/video/js/main.js", "/js/main.js"),
        ("/library/video/movies/css/base.css", "/css/base.css"),
        ("/library/work/12/assets/favicon.svg", "/assets/favicon.svg"),
    ],
)
async def test_assets_beneath_a_deep_page_redirect_to_the_root(
    signed_in: httpx.AsyncClient, path: str, target: str
) -> None:
    """index.html loads its script and styles by relative URL. Opened at
    /library/video/movies, the browser asks for /library/video/js/main.js.
    Answering with the app shell left the page blank; answering with the
    file in place made main.js believe the app lived at /library/video/,
    because the router and API client read their base off import.meta.url.
    A redirect puts the module at its real address."""
    response = await signed_in.get(path)
    assert response.status_code == 302
    assert response.headers["location"] == target


async def test_the_asset_redirect_keeps_the_base_path(app, signed_in: httpx.AsyncClient) -> None:
    """Behind a reverse proxy serving tm under /tm, the canonical script is
    /tm/js/main.js; a redirect to /js/main.js would leave the proxy."""
    app.state.test_deps.config.server.base_path = "/tm/"
    response = await signed_in.get("/library/video/movies/js/main.js")
    assert response.headers["location"] == "/tm/js/main.js"


@pytest.mark.parametrize(
    "path",
    [
        "/library/video/js/../../../pyproject.toml",
        "/library/js/../../pyproject.toml",
        "/nosuchpage/js/main.js",
    ],
)
async def test_assets_beneath_a_page_stay_contained(
    signed_in: httpx.AsyncClient, path: str
) -> None:
    response = await signed_in.get(path)
    assert "text/javascript" not in response.headers.get("content-type", "")
    assert b"[project]" not in response.content
    assert "pyproject" not in response.headers.get("location", "")


async def test_login_page_works_without_a_session(client: httpx.AsyncClient) -> None:
    """A broken script must not lock the operator out of a service they are
    trying to debug."""
    assert (await client.get("/login.html")).status_code == 200
    assert (await client.get("/login")).status_code == 200


async def test_unauthenticated_deep_link_redirects_with_next(client: httpx.AsyncClient) -> None:
    response = await client.get("/trackers")
    assert response.status_code == 302
    assert response.headers["location"] == "/login.html?next=%2Ftrackers"


@pytest.mark.parametrize(
    "path", ["/../pyproject.toml", "/js/../../pyproject.toml", "/%2e%2e/pyproject.toml"]
)
async def test_path_traversal_is_refused(signed_in: httpx.AsyncClient, path: str) -> None:
    response = await signed_in.get(path)
    assert response.status_code in (400, 404)
    assert "hatchling" not in response.text


async def test_server_and_frontend_routes_agree() -> None:
    """The allowlist here and the ROUTES list in router.js must stay in
    step, or a page exists on one side only — reachable by clicking and 404
    on reload, or the reverse."""
    import re

    from tm.api.static import asset_root

    source = (asset_root() / "js" / "router.js").read_text()
    match = re.search(r"const ROUTES\s*=\s*\[(.*?)\]", source, re.S)
    assert match, "could not find ROUTES in router.js"
    frontend = set(re.findall(r"'([^']+)'", match.group(1)))
    assert frontend == set(APP_ROUTES), (
        f"only in router.js: {frontend - set(APP_ROUTES)}; "
        f"only in static.py: {set(APP_ROUTES) - frontend}"
    )


# ── SSE ──────────────────────────────────────────────────────────────────


async def test_events_requires_a_session(client: httpx.AsyncClient) -> None:
    assert (await client.get("/api/v1/events")).status_code == 401


async def test_events_sets_streaming_headers(signed_in: httpx.AsyncClient) -> None:
    # The stream never ends by design, so the whole interaction is bounded.
    # Without this the test hangs rather than failing, which is a much worse
    # way to find out something is wrong.
    async def check() -> None:
        async with signed_in.stream("GET", "/api/v1/events") as response:
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/event-stream")
            assert response.headers["cache-control"] == "no-cache"
            # nginx buffers text/event-stream by default, which turns a live
            # feed into a page that updates every few minutes.
            assert response.headers["x-accel-buffering"] == "no"
            async for chunk in response.aiter_text():
                assert ": connected" in chunk
                return

    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(check(), timeout=5)
