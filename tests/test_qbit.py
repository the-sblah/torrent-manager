"""The qBittorrent client.

Most of these pin behaviours that were only discovered against real
instances: the 204 login, the endpoint rename in 5.0, and the fact that
qBittorrent reports some failures with HTTP 200.
"""

from __future__ import annotations

import asyncio

import pytest

from tests.fake_qbit import FakeQbit
from tm.qbit import (
    AddOptions,
    BannedError,
    Client,
    Config,
    Limits,
    NamedFile,
    Pool,
    QbitError,
    UnauthorisedError,
    compare_versions,
)


def make(fake: FakeQbit, **cfg: object) -> Client:
    return Client(
        Config(base_url="http://qbit.test:8080", username="u", password="p", **cfg),  # type: ignore[arg-type]
        transport=fake.transport(),
    )


@pytest.fixture
def fake() -> FakeQbit:
    return FakeQbit()


@pytest.fixture
async def client(fake: FakeQbit):
    async with make(fake) as c:
        yield c


# ── Login ────────────────────────────────────────────────────────────────


async def test_login_ok(client: Client, fake: FakeQbit) -> None:
    await client.login()
    assert fake.logins == 1
    assert client.versions == ("2.11.2", "v5.0.0")


async def test_login_accepts_204_when_auth_is_bypassed(fake: FakeQbit) -> None:
    """qBittorrent answers 204 with no body when authentication is bypassed
    for the caller's subnet — the default on many seedboxes. Treating only
    200-with-Ok. as success makes those instances unusable, which is
    exactly the bug this reproduces."""
    fake.login_mode = "bypass"
    async with make(fake) as client:
        await client.login()
        assert await client.torrent_count() == 0


async def test_login_rejects_only_an_explicit_fails_body(fake: FakeQbit) -> None:
    fake.login_mode = "fail"
    async with make(fake) as client:
        with pytest.raises(UnauthorisedError):
            await client.login()


async def test_login_403_is_reported_as_a_ban(fake: FakeQbit) -> None:
    """qBittorrent bans the IP after repeated failed logins, and telling
    the operator to check their password would send them the wrong way."""
    fake.login_mode = "ban"
    async with make(fake) as client:
        with pytest.raises(BannedError):
            await client.login()


async def test_login_happens_once_for_many_concurrent_calls(client: Client, fake: FakeQbit) -> None:
    """A burst must produce one login, not ten; ten would look like a
    brute-force attempt to the instance."""
    await asyncio.gather(*(client.torrent_count() for _ in range(10)))
    assert fake.logins == 1


async def test_session_expiry_triggers_one_retry(client: Client, fake: FakeQbit) -> None:
    await client.login()
    fake.expire_next = 1
    assert await client.torrent_count() == 0
    assert fake.logins == 2


async def test_referer_is_always_sent(client: Client, fake: FakeQbit) -> None:
    """qBittorrent rejects cross-origin-looking requests without one."""
    await client.torrent_count()
    assert fake.requests
    for request in fake.requests:
        assert request.headers.get("referer") == "http://qbit.test:8080"


def test_empty_base_url_is_rejected() -> None:
    with pytest.raises(QbitError, match="base URL"):
        Client(Config(base_url="  "))


def test_base_url_trailing_slash_is_trimmed(fake: FakeQbit) -> None:
    client = Client(Config(base_url="http://x.test:8080/"), transport=fake.transport())
    assert client.cfg.base_url == "http://x.test:8080"


# ── Version comparison and the 5.0 rename ────────────────────────────────


@pytest.mark.parametrize(
    ("a", "b", "sign"),
    [
        ("2.11", "2.11", 0),
        ("2.11.2", "2.11", 1),
        ("2.10.4", "2.11", -1),
        ("2.9", "2.11", -1),
        ("3.0", "2.11", 1),
        ("", "2.11", -1),
        ("v2.11", "2.11", 0),
        ("garbage", "2.11", -1),
    ],
)
def test_compare_versions(a: str, b: str, sign: int) -> None:
    assert compare_versions(a, b) == sign


async def test_modern_instance_uses_stop_and_start(client: Client, fake: FakeQbit) -> None:
    await client.stop(["abc"])
    await client.start(["abc"])
    assert "/api/v2/torrents/stop" in fake.paths()
    assert "/api/v2/torrents/start" in fake.paths()


async def test_old_instance_uses_pause_and_resume(fake: FakeQbit) -> None:
    fake.api_version = "2.8.3"
    fake.app_version = "v4.5.0"
    async with make(fake) as client:
        await client.stop(["abc"])
        await client.start(["abc"])
    assert "/api/v2/torrents/pause" in fake.paths()
    assert "/api/v2/torrents/resume" in fake.paths()


async def test_the_very_first_call_picks_the_right_endpoint(fake: FakeQbit) -> None:
    """The endpoint name is chosen before the request is built, so probing
    lazily inside the request path made the first call after startup always
    pick the older name. That was a real bug; this is its regression test."""
    async with make(fake) as client:
        await client.stop(["abc"])  # no prior call of any kind
    assert "/api/v2/torrents/stop" in fake.paths()
    assert "/api/v2/torrents/pause" not in fake.paths()


async def test_add_paused_uses_the_renamed_field(fake: FakeQbit) -> None:
    """`paused` became `stopped` alongside the endpoint rename."""
    async with make(fake) as client:
        await client.add(AddOptions(urls=["magnet:?xt=1"], paused=True))
    body = fake.calls_to("torrents/add")[0].content
    assert b"stopped=true" in body
    assert b"paused=true" not in body

    old = FakeQbit(api_version="2.8.3")
    async with make(old) as client:
        await client.add(AddOptions(urls=["magnet:?xt=1"], paused=True))
    body = old.calls_to("torrents/add")[0].content
    assert b"paused=true" in body
    assert b"stopped=true" not in body


async def test_unchecked_means_started_not_the_instances_default(fake: FakeQbit) -> None:
    """Left out, the field lets qBittorrent's own "do not start the download
    automatically" decide: an unchecked "add stopped" box added a torrent
    stopped on an instance with that preference on. False is sent as false;
    only None leaves it to the instance."""
    async with make(fake) as client:
        await client.add(AddOptions(urls=["magnet:?xt=1"], paused=False))
        await client.add(AddOptions(urls=["magnet:?xt=2"]))
    started, default = (fake._form(c) for c in fake.calls_to("torrents/add"))
    assert started.get("stopped") == "false"
    assert "stopped" not in default and "paused" not in default


# ── Reads ────────────────────────────────────────────────────────────────


async def test_sync_main_data_full_and_incremental(client: Client) -> None:
    full = await client.sync_main_data(0)
    assert full.full_update is True
    assert full.rid == 7
    assert full.categories == {"films": "/d/films"}
    assert full.tags == ["keep"]

    delta = await client.sync_main_data(7)
    assert delta.full_update is False


async def test_trackers_filters_the_pseudo_entries(client: Client, fake: FakeQbit) -> None:
    """DHT, PeX and LSD are not trackers and would pollute attribution."""
    fake.torrents["abc"] = {"name": "x"}
    trackers = await client.trackers("abc")
    assert [t.url for t in trackers] == ["https://tracker.example/abc/announce"]
    assert trackers[0].status == 2
    assert trackers[0].num_peers == 4


async def test_categories_flattens_to_save_paths(client: Client) -> None:
    assert await client.categories() == {"films": "/d/films"}


async def test_tags(client: Client) -> None:
    assert await client.tags() == ["keep", "hnr"]


async def test_preferences(client: Client) -> None:
    assert (await client.preferences())["save_path"] == "/downloads"


async def test_files_and_peers(client: Client) -> None:
    assert (await client.files("abc"))[0]["name"] == "a.mkv"
    assert "peers" in await client.peers("abc")


async def test_export_returns_raw_bytes(client: Client, fake: FakeQbit) -> None:
    """The export is bencode, not text; decoding it would corrupt the
    piece hashes."""
    assert await client.export("abc") == fake.export_data


async def test_empty_export_is_an_error(client: Client, fake: FakeQbit) -> None:
    fake.export_data = b""
    with pytest.raises(QbitError, match="no data"):
        await client.export("abc")


async def test_malformed_json_is_a_clear_error(fake: FakeQbit) -> None:
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("auth/login"):
            return httpx.Response(200, text="Ok.")
        return httpx.Response(200, text="not json")

    client = Client(Config(base_url="http://x.test"), transport=httpx.MockTransport(handler))
    async with client:
        with pytest.raises(QbitError, match="decoding"):
            await client.torrent_count()


# ── Writes ───────────────────────────────────────────────────────────────


async def test_batched_hashes_are_pipe_separated(client: Client, fake: FakeQbit) -> None:
    """One call acting on a batch is the whole point of the parameter."""
    await client.recheck(["a", "b", "c"])
    assert fake.last_form()["hashes"] == "a|b|c"


async def test_set_category_and_tags(client: Client, fake: FakeQbit) -> None:
    await client.set_category(["a"], "films")
    assert fake.last_form()["category"] == "films"
    await client.add_tags(["a"], ["x", "y"])
    assert fake.last_form()["tags"] == "x,y"


async def test_delete_passes_the_data_flag(client: Client, fake: FakeQbit) -> None:
    await client.delete(["a"], delete_files=True)
    assert fake.last_form()["deleteFiles"] == "true"
    await client.delete(["a"], delete_files=False)
    assert fake.last_form()["deleteFiles"] == "false"


async def test_set_limits_only_calls_what_was_asked_for(client: Client, fake: FakeQbit) -> None:
    await client.set_limits(["a"], Limits(upload_bytes=1024))
    assert fake.calls_to("setUploadLimit")
    assert not fake.calls_to("setDownloadLimit")
    assert not fake.calls_to("setShareLimits")


async def test_share_limits_use_minus_two_for_unset(client: Client, fake: FakeQbit) -> None:
    """-2 means "use the global limit"; sending 0 would mean "never seed"."""
    await client.set_limits(["a"], Limits(ratio=1.5))
    form = fake.last_form()
    assert form["ratioLimit"] == "1.5"
    assert form["seedingTimeLimit"] == "-2"


async def test_ratio_is_formatted_without_a_trailing_zero(client: Client, fake: FakeQbit) -> None:
    await client.set_limits(["a"], Limits(ratio=2.0))
    assert fake.last_form()["ratioLimit"] == "2"


async def test_add_requires_something_to_add(client: Client) -> None:
    with pytest.raises(QbitError, match="nothing to add"):
        await client.add(AddOptions())


async def test_add_sends_files_and_fields_together(client: Client, fake: FakeQbit) -> None:
    await client.add(
        AddOptions(
            files=[NamedFile(name="x.torrent", data=b"d1:ai1ee")],
            category="films",
            tags=["a", "b"],
            save_path="/d",
        )
    )
    body = fake.calls_to("torrents/add")[0].content
    assert b"d1:ai1ee" in body
    assert b"films" in body
    assert b"/d" in body


async def test_add_reports_a_fails_body_despite_http_200(fake: FakeQbit) -> None:
    """qBittorrent answers "Fails." with HTTP 200 when it rejects every
    torrent in the request."""
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("auth/login"):
            return httpx.Response(200, text="Ok.")
        if request.url.path.endswith("torrents/add"):
            return httpx.Response(200, text="Fails.")
        return httpx.Response(200, text="2.11.2")

    client = Client(Config(base_url="http://x.test"), transport=httpx.MockTransport(handler))
    async with client:
        with pytest.raises(QbitError, match="rejected the torrent"):
            await client.add(AddOptions(urls=["magnet:?xt=1"]))


# ── Pool ─────────────────────────────────────────────────────────────────


async def test_pool_reuses_a_client_for_the_same_config() -> None:
    pool = Pool()
    cfg = Config(base_url="http://a.test", username="u", password="p")
    assert await pool.get(1, cfg) is await pool.get(1, cfg)
    await pool.aclose()


async def test_pool_rebuilds_when_the_config_changes() -> None:
    """An edit in the UI must take effect immediately, not at restart."""
    pool = Pool()
    first = await pool.get(1, Config(base_url="http://a.test", password="old"))
    second = await pool.get(1, Config(base_url="http://a.test", password="new"))
    assert first is not second
    await pool.aclose()


async def test_pool_separates_instances() -> None:
    pool = Pool()
    a = await pool.get(1, Config(base_url="http://a.test"))
    b = await pool.get(2, Config(base_url="http://b.test"))
    assert a is not b
    await pool.aclose()


async def test_pool_drop_and_retain() -> None:
    pool = Pool()
    cfg = Config(base_url="http://a.test")
    first = await pool.get(1, cfg)
    await pool.drop(1)
    assert await pool.get(1, cfg) is not first

    await pool.get(2, Config(base_url="http://b.test"))
    await pool.retain({2})
    assert await pool.get(1, cfg) is not first
    await pool.aclose()


# ── Categories ───────────────────────────────────────────────────────────


async def test_set_category_to_an_unknown_name_is_refused(client, fake: FakeQbit) -> None:
    """What a real instance does, and why the library creates first."""
    with pytest.raises(QbitError):
        await client.set_category(["aaaa"], "apps-mac")


async def test_ensure_category_creates_only_when_missing(client, fake: FakeQbit) -> None:
    await client.ensure_category("films")
    assert not fake.calls_to("/createCategory"), "films already exists"

    await client.ensure_category("apps-mac")
    assert len(fake.calls_to("/createCategory")) == 1
    await client.set_category(["aaaa"], "apps-mac")


async def test_ensure_category_tolerates_losing_a_race(client, fake: FakeQbit) -> None:
    """Created by someone else between the read and the create: the create
    answers 409, and that is fine because the category now exists."""
    fake.categories["apps-mac"] = ""
    fake.hide_once = {"apps-mac"}
    await client.ensure_category("apps-mac")
    assert len(fake.calls_to("/createCategory")) == 1, "the race was actually run"


async def test_ensure_category_reports_a_create_that_really_failed(client, fake: FakeQbit) -> None:
    """A 409 for an invalid name leaves no category behind; that must not be
    mistaken for having lost a race."""
    with pytest.raises(QbitError):
        await client.ensure_category("bad\\name")
