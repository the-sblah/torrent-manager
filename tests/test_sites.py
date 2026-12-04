"""Reading your stats on tracker sites: Gazelle and UNIT3D, against fakes
shaped like each engine; the account store, the worker, the API and the
commands."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime

import httpx
import pytest
from typer.testing import CliRunner

from tests.conftest import PASSWORD
from tests.fake_sites import (
    GIB,
    TIB,
    TITLED_BAR,
    FakeFlareSolverr,
    FakeGazelle,
    FakeMam,
    FakeUnit3d,
    FakeXbtit,
)
from tm import __version__, secret
from tm import auth as tm_auth
from tm.action import Dispatcher
from tm.api import Deps, create_app
from tm.cli import EXIT_AUTH, EXIT_CONFIG, _register_subcommands, app
from tm.config import Config
from tm.models import Tracker, TrackerStats
from tm.qbit import Pool
from tm.sites import SiteError, parse_number, parse_size
from tm.sites.unit3d import parse_cookie
from tm.sites.worker import SiteStats
from tm.sse import Hub
from tm.store import InvalidError, NotFoundError, Store
from tm.store.base import now
from tm.store.prowlarr import SEALED

_register_subcommands()

#: Longer than the fake UNIT3D's honeypot minimum (0.2 s), as the real
#: default (3 s) is longer than a real one's.
DELAY = 0.25


# ── Reading numbers as sites print them ──────────────────────────────────


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("1.5 TiB", int(1.5 * TIB)),
        ("512 GiB", 512 * GIB),
        ("512 GB", 512 * GIB),
        ("0 B", 0),
        ("1,024.5 MiB", int(1024.5 * 1024**2)),
        ("1 024,5 MiB", int(1024.5 * 1024**2)),
        (" 2.00 TiB", 2 * TIB),
        ("", None),
        ("n/a", None),
    ],
)
def test_parse_size(text: str, value: int | None) -> None:
    assert parse_size(text) == value


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("12,345.67", 12345.67),
        ("12.345,67", 12345.67),
        ("1,234", 1234.0),
        ("3.00", 3.0),
        ("x", None),
    ],
)
def test_parse_number(text: str, value: float | None) -> None:
    assert parse_number(text) == value


def test_a_pasted_cookie() -> None:
    assert parse_cookie("Cookie: laravel_session=abc; remember_web_59=xyz") == {
        "laravel_session": "abc",
        "remember_web_59": "xyz",
    }
    assert parse_cookie("abc") == {"laravel_session": "abc"}


# ── Accounts in the store ────────────────────────────────────────────────


@pytest.fixture
async def tracker(store: Store) -> int:
    return await store.upsert_tracker(
        Tracker(slug="site", name="Site", site_url="https://site.test")
    )


async def test_the_secret_is_sealed_and_never_served(store: Store, tracker: int) -> None:
    account = await store.set_tracker_account(
        tracker,
        engine="gazelle",
        base_url="https://gz.test/",
        auth="api_key",
        secret_value="s3cr3t-key",
    )
    assert account.base_url == "https://gz.test", "the trailing slash goes"
    assert account.has_secret and "s3cr3t" not in json.dumps(account.model_dump())
    raw = await store.fetch_value("SELECT secret_enc FROM tracker_accounts")
    assert b"s3cr3t" not in raw, "sealed"
    opened = await store.get_tracker_account(tracker, open_secrets=True)
    assert opened.secret == "s3cr3t-key"


@pytest.mark.parametrize(
    ("engine", "auth", "message"),
    [
        ("tbdev", "password", "unknown engine"),
        ("gazelle", "cookie", "logs in with api_key or password"),
        ("unit3d", "api_key", "logs in with password or cookie"),
    ],
)
async def test_an_engine_takes_its_own_ways_in(
    store: Store, tracker: int, engine: str, auth: str, message: str
) -> None:
    with pytest.raises(InvalidError, match=message):
        await store.set_tracker_account(
            tracker,
            engine=engine,
            base_url="https://x.test",
            auth=auth,
            username="u",
            secret_value="s",
        )


async def test_what_an_account_needs(store: Store, tracker: int) -> None:
    with pytest.raises(InvalidError, match="username"):
        await store.set_tracker_account(
            tracker, engine="unit3d", base_url="https://x.test", auth="password", secret_value="s"
        )
    with pytest.raises(InvalidError, match="api key is needed"):
        await store.set_tracker_account(
            tracker, engine="gazelle", base_url="https://x.test", auth="api_key"
        )
    with pytest.raises(InvalidError, match="site address"):
        await store.set_tracker_account(
            tracker, engine="gazelle", base_url="ftp://x.test", auth="api_key", secret_value="s"
        )


async def test_changing_how_tm_logs_in_drops_the_session(store: Store, tracker: int) -> None:
    await store.set_tracker_account(
        tracker,
        engine="unit3d",
        base_url="https://u.test",
        auth="password",
        username="me",
        secret_value="pw",
    )
    await store.save_site_session(tracker, {"laravel_session": "abc"})

    # The same login, secret kept: the session stays.
    await store.set_tracker_account(
        tracker,
        engine="unit3d",
        base_url="https://u.test",
        auth="password",
        username="me",
        enabled=False,
    )
    assert (await store.get_tracker_account(tracker, open_secrets=True)).session == {
        "laravel_session": "abc"
    }
    # Another user: it goes, and the password is kept.
    await store.set_tracker_account(
        tracker, engine="unit3d", base_url="https://u.test", auth="password", username="other"
    )
    account = await store.get_tracker_account(tracker, open_secrets=True)
    assert account.session == {} and account.secret == "pw"
    # Another way in needs its own secret.
    with pytest.raises(InvalidError, match="cookie is needed"):
        await store.set_tracker_account(
            tracker, engine="unit3d", base_url="https://u.test", auth="cookie"
        )


async def test_rotation_reseals_every_credential(store: Store, tracker: int) -> None:
    """Every sealed column is rotated; the TMDB key and the announce URLs
    once were not, and were unreadable after a rotation."""
    from tm.models import UploadTemplate

    await store.set_tracker_account(
        tracker,
        engine="unit3d",
        base_url="https://u.test",
        auth="password",
        username="me",
        secret_value="pw",
    )
    await store.save_site_session(tracker, {"laravel_session": "abc"})
    await store.set_tmdb(api_key="tmdb-key")
    await store.set_upload_template(
        UploadTemplate(tracker="site", announce_url="https://a/PASSKEY")
    )

    await store.rotate_secrets(secret.Box(secret.generate_key()))

    account = await store.get_tracker_account(tracker, open_secrets=True)
    assert (account.secret, account.session) == ("pw", {"laravel_session": "abc"})
    assert (await store.get_tmdb()).api_key == "tmdb-key"
    assert (await store.upload_template("site")).announce_url == "https://a/PASSKEY"


async def test_every_sealed_column_is_rotated(store: Store) -> None:
    """A new *_enc column must be added to SEALED, or a rotation leaves it
    unreadable."""
    sealed = set()
    for (table,) in await store.fetch_all("SELECT name FROM sqlite_master WHERE type = 'table'"):
        for column in await store.fetch_all(f"PRAGMA table_info('{table}')"):
            if column[1].endswith("_enc"):
                sealed.add((table, column[1]))
    assert sealed == {(table, column) for table, _, column, _ in SEALED}


# ── Gazelle ──────────────────────────────────────────────────────────────


async def gazelle_account(store: Store, tracker: int, auth: str, value: str) -> None:
    await store.set_tracker_account(
        tracker,
        engine="gazelle",
        base_url="https://gz.test",
        auth=auth,
        username="me",
        secret_value=value,
    )


async def test_gazelle_with_an_api_key(store: Store, tracker: int) -> None:
    site = FakeGazelle()
    await gazelle_account(store, tracker, "api_key", "key-123")
    stats = await SiteStats(store, transport=site.transport(), login_delay=DELAY).refresh(tracker)
    assert (stats.uploaded, stats.downloaded, stats.ratio) == (2 * TIB, TIB, 2.0)
    assert stats.required_ratio == 0.6 and stats.user_class == "Power User"
    assert stats.buffer == int(2 * TIB / 0.6) - TIB, "what can still be downloaded"
    assert (stats.bonus, stats.seeding, stats.leeching) == (1234, 120, 2)
    assert stats.hit_and_runs is None, "Gazelle has none: unknown, not zero"
    assert site.logins == 0


async def test_gazelle_paranoia_hides_only_the_counts(store: Store, tracker: int) -> None:
    site = FakeGazelle()
    site.paranoid = True
    await gazelle_account(store, tracker, "api_key", "key-123")
    stats = await SiteStats(store, transport=site.transport(), login_delay=DELAY).refresh(tracker)
    assert stats.ratio == 2.0 and (stats.seeding, stats.leeching) == (None, None)


async def test_a_refused_api_key(store: Store, tracker: int) -> None:
    await gazelle_account(store, tracker, "api_key", "wrong")
    with pytest.raises(SiteError, match="API key was refused") as caught:
        await SiteStats(store, transport=FakeGazelle().transport(), login_delay=DELAY).refresh(
            tracker
        )
    assert caught.value.reason == "auth"
    account = await store.get_tracker_account(tracker)
    assert account.last_error == "the API key was refused" and account.last_attempt_at
    assert await store.site_stats_history(tracker) == []


async def test_gazelle_logs_in_once_and_reuses_the_session(store: Store, tracker: int) -> None:
    site = FakeGazelle()
    worker = SiteStats(store, transport=site.transport(), login_delay=DELAY)
    await gazelle_account(store, tracker, "password", "pw")
    await worker.refresh(tracker)
    await worker.refresh(tracker)
    assert site.logins == 1, "the second reading used the saved session"

    site.sessions.clear()  # the site ended it
    await worker.refresh(tracker)
    assert site.logins == 2, "an ended session is replaced by a new login"
    assert len(await store.site_stats_history(tracker)) >= 1


async def test_gazelle_two_factor_says_what_to_do(store: Store, tracker: int) -> None:
    site = FakeGazelle()
    site.two_factor = True
    await gazelle_account(store, tracker, "password", "pw")
    with pytest.raises(SiteError, match="API key instead") as caught:
        await SiteStats(store, transport=site.transport(), login_delay=DELAY).refresh(tracker)
    assert caught.value.reason == "two_factor"


async def test_a_wrong_password(store: Store, tracker: int) -> None:
    await gazelle_account(store, tracker, "password", "nope")
    with pytest.raises(SiteError, match="refused") as caught:
        await SiteStats(store, transport=FakeGazelle().transport(), login_delay=DELAY).refresh(
            tracker
        )
    assert caught.value.reason == "auth"


# ── UNIT3D ───────────────────────────────────────────────────────────────


async def unit3d_account(store: Store, tracker: int, auth: str, value: str) -> None:
    await store.set_tracker_account(
        tracker,
        engine="unit3d",
        base_url="https://unit3d.test",
        auth=auth,
        username="me",
        secret_value=value,
    )


async def test_unit3d_logs_in_through_its_form(store: Store, tracker: int) -> None:
    site = FakeUnit3d()
    await unit3d_account(store, tracker, "password", "pw")
    stats = await SiteStats(store, transport=site.transport(), login_delay=DELAY).refresh(tracker)
    assert site.posted["_token"] == "csrf-abc", "the CSRF token went back"
    assert "my_name_x7" in site.posted and site.posted["valid_from"] == "enc-123", (
        "and the honeypot fields, as the form had them"
    )
    assert (stats.uploaded, stats.downloaded) == (int(1.5 * TIB), 512 * GIB)
    assert (stats.ratio, stats.buffer, stats.bonus) == (3.0, round(1.1 * TIB), 12345.67)
    assert (stats.seeding, stats.leeching, stats.hit_and_runs) == (321, 1, 1)
    assert stats.required_ratio is None

    await SiteStats(store, transport=site.transport(), login_delay=DELAY).refresh(tracker)
    assert site.logins == 1, "the session is reused"


async def test_a_form_sent_back_too_fast_is_not_blamed_on_the_password(
    store: Store, tracker: int
) -> None:
    """UNIT3D's honeypot refuses a form sent back sooner than a person could
    have, by showing the login page again with no message. That once read
    as "the username or password was refused"."""
    site = FakeUnit3d(min_seconds=0.2)
    await unit3d_account(store, tracker, "password", "pw")
    with pytest.raises(SiteError) as caught:
        await SiteStats(store, transport=site.transport(), login_delay=0).refresh(tracker)
    message = str(caught.value)
    assert "without saying why" in message and "anti-bot" in message
    assert "password was refused" not in message

    # Left the time a person would take, the same login goes through.
    stats = await SiteStats(store, transport=site.transport(), login_delay=DELAY).refresh(tracker)
    assert stats.ratio == 3.0


async def test_a_refusal_quotes_the_site(store: Store, tracker: int) -> None:
    await unit3d_account(store, tracker, "password", "wrong")
    with pytest.raises(SiteError, match="These credentials do not match our records") as caught:
        await SiteStats(store, transport=FakeUnit3d().transport(), login_delay=DELAY).refresh(
            tracker
        )
    assert caught.value.reason == "auth"

    site = FakeUnit3d()
    site.throttled = True
    await unit3d_account(store, tracker, "password", "pw")
    with pytest.raises(SiteError, match="Too many login attempts"):
        await SiteStats(store, transport=site.transport(), login_delay=DELAY).refresh(tracker)


async def test_a_lost_session_cookie_is_named(store: Store, tracker: int) -> None:
    """The form's session cookie did not come back — a 419, which is about
    the address, not the password."""

    site = FakeUnit3d()
    inner = site.transport()

    async def forgetful(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            request.headers.pop("cookie", None)
        return await inner.handle_async_request(request)

    await unit3d_account(store, tracker, "password", "pw")
    with pytest.raises(SiteError, match="HTTP 419") as caught:
        await SiteStats(store, transport=httpx.MockTransport(forgetful), login_delay=DELAY).refresh(
            tracker
        )
    assert "with or without www" in str(caught.value)


def test_the_pages_a_login_saw_can_be_saved(tmp_path, monkeypatch) -> None:
    """For a login that fails on a real site: every page, to read what it
    said — and never the password, which only the request carried."""
    import stat

    runner = CliRunner()
    config = tmp_path / "config.yaml"
    config.write_text(f"database:\n  path: {tmp_path / 'tm.db'}\nlog:\n  level: error\n")

    def tm(*args: str, stdin: str = ""):
        return runner.invoke(app, ["--config", str(config), *args], input=stdin)

    assert tm("migrate").exit_code == 0
    assert (
        tm("tracker", "add", "u3", "--name", "U3", "--site-url", "https://unit3d.test").exit_code
        == 0
    )
    assert (
        tm(
            "tracker",
            "account",
            "set",
            "u3",
            "--engine",
            "unit3d",
            "--auth",
            "password",
            "-u",
            "me",
            stdin="wrong-horse-battery\n",
        ).exit_code
        == 0
    )

    site = FakeUnit3d()
    real = SiteStats.__init__

    def with_fake(self, store, hub=None, *, transport=None, login_delay=None):
        real(self, store, hub, transport=site.transport(), login_delay=DELAY)

    monkeypatch.setattr(SiteStats, "__init__", with_fake)
    pages = tmp_path / "pages"
    failed = tm("tracker", "account", "refresh", "u3", "--save-pages", str(pages))
    assert failed.exit_code == EXIT_AUTH
    assert "do not match our records" in failed.stderr

    saved = sorted(pages.iterdir())
    assert [p.name.split("-", 1)[1] for p in saved] == [
        "200-login.html",  # the form
        "302-login.html",  # sent back...
        "200-login.html",  # ...to the form, with the reason
    ]
    assert stat.S_IMODE(pages.stat().st_mode) == 0o700
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in saved)
    assert not any("wrong-horse-battery" in p.read_text() for p in saved)


def test_a_login_form_is_filled_in_as_a_browser_would() -> None:
    """Every named field goes back — hidden ones, and text fields CSS
    hides, which UNIT3D's invisible captcha requires, empty. Only checked
    boxes, the selected option, and textareas' text."""
    from tm.sites.unit3d import parse_login_form

    _, fields, captcha = parse_login_form(
        """<form action="/login">
             <input type="hidden" name="_token" value="t">
             <div style="display:none"><input type="text" name="empty_me" value=""></div>
             <input type="checkbox" name="unchecked" value="1">
             <input type="checkbox" name="checked" checked>
             <select name="lang"><option value="en">en</option>
               <option value="fr" selected>fr</option></select>
             <textarea name="note">hi</textarea>
             <input type="submit" name="go" value="Login">
           </form>"""
    )
    assert fields == {"_token": "t", "empty_me": "", "checked": "on", "lang": "fr", "note": "hi"}
    assert not captcha


async def test_the_browser_identity_is_what_the_site_sees(store: Store, tracker: int) -> None:
    from tm.models import SiteIdentity

    firefox = "Mozilla/5.0 (X11; Linux x86_64; rv:150.0) Gecko/20100101 Firefox/150.0"
    await store.set_site_identity(
        SiteIdentity(user_agent=firefox, accept_language="fr-FR,fr;q=0.9")
    )
    site = FakeUnit3d()
    await unit3d_account(store, tracker, "password", "pw")
    await SiteStats(store, transport=site.transport(), login_delay=DELAY).refresh(tracker)
    assert set(site.seen) == {(firefox, "fr-FR,fr;q=0.9")}, "on every request"

    await store.set_site_identity(SiteIdentity())
    site.seen.clear()
    await store.save_site_session(tracker, {})
    await SiteStats(store, transport=site.transport(), login_delay=DELAY).refresh(tracker)
    assert {ua for ua, _ in site.seen} == {f"torrent-manager/{__version__}"}


async def test_an_identity_is_one_line(store: Store) -> None:
    from tm.models import SiteIdentity

    with pytest.raises(InvalidError, match="one line"):
        await store.set_site_identity(SiteIdentity(user_agent="x\r\nX-Evil: 1"))


async def test_the_identity_over_http(api: httpx.AsyncClient) -> None:
    body = (await api.get("/api/v1/site-identity")).json()
    assert body["user_agent"] == "" and body["default_user_agent"].startswith("torrent-manager/")
    saved = await api.put(
        "/api/v1/site-identity",
        json={"user_agent": " Mozilla/5.0 Firefox ", "accept_language": "fr"},
    )
    assert saved.json()["user_agent"] == "Mozilla/5.0 Firefox"
    assert (await api.get("/api/v1/site-identity")).json()["accept_language"] == "fr"


FIREFOX = "Mozilla/5.0 (X11; Linux x86_64; rv:150.0) Gecko/20100101 Firefox/150.0"
CHROME = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
)
EDGE = f"{CHROME} Edg/141.0.0.0"
SAFARI = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/19.0 Safari/605.1.15"
)


def test_each_browser_sends_its_own_headers_in_its_order() -> None:
    from tm.models import SiteIdentity
    from tm.sites import headers_for

    firefox = list(headers_for(SiteIdentity(user_agent=FIREFOX, accept_language="fr")))
    assert firefox == [
        "User-Agent",
        "Accept",
        "Accept-Language",
        "Accept-Encoding",
        "Upgrade-Insecure-Requests",
        "Sec-Fetch-Dest",
        "Sec-Fetch-Mode",
        "Sec-Fetch-Site",
        "Sec-Fetch-User",
        "Priority",
    ]
    chrome = headers_for(SiteIdentity(user_agent=CHROME))
    assert list(chrome)[:3] == ["sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform"]
    assert chrome["sec-ch-ua"] == (
        '"Not?A_Brand";v="99", "Chromium";v="141", "Google Chrome";v="141"'
    )
    assert chrome["sec-ch-ua-platform"] == '"Windows"' and chrome["sec-ch-ua-mobile"] == "?0"
    assert "image/avif" in chrome["Accept"]
    assert '"Microsoft Edge";v="141"' in headers_for(SiteIdentity(user_agent=EDGE))["sec-ch-ua"]
    safari = headers_for(SiteIdentity(user_agent=SAFARI))
    assert "sec-ch-ua" not in safari and "Sec-Fetch-User" not in safari
    for agent in (FIREFOX, CHROME, SAFARI):
        # Never br or zstd: a site taking tm at its word would send pages
        # it cannot read.
        assert headers_for(SiteIdentity(user_agent=agent))["Accept-Encoding"] == "gzip, deflate"
    own = headers_for(SiteIdentity())
    assert list(own) == ["User-Agent", "Accept"], "tm's own identity pretends nothing"


def test_extra_headers_come_last_and_replace() -> None:
    from tm.models import SiteIdentity
    from tm.sites import headers_for

    headers = headers_for(
        SiteIdentity(user_agent=FIREFOX, extra_headers="DNT: 1\nsec-fetch-user: ?0")
    )
    assert list(headers)[-2:] == ["DNT", "sec-fetch-user"]
    assert headers["sec-fetch-user"] == "?0" and "Sec-Fetch-User" not in headers


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("Cookie: a=b", "set by tm itself"),
        ("host: x", "set by tm itself"),
        ("DNT 1", "not a header"),
        ("Bad Name: 1", "not a header"),
        ("DNT:", "not a header"),
    ],
)
async def test_an_extra_header_tm_sets_or_not_a_header_is_refused(
    store: Store, text: str, error: str
) -> None:
    from tm.models import SiteIdentity

    with pytest.raises(InvalidError, match=error):
        await store.set_site_identity(SiteIdentity(extra_headers=f"DNT: 1\n{text}"))


async def test_a_browser_navigates_from_page_to_page() -> None:
    """The first page is opened directly; each next one comes from the
    last, and a form posts from its page, with its Origin."""
    from tm.models import SiteIdentity, TrackerAccount
    from tm.sites import client

    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/go":
            return httpx.Response(302, headers={"location": "https://site.test/home"})
        return httpx.Response(200, text="ok")

    account = TrackerAccount(engine="xbtit", base_url="https://site.test", auth="password")
    identity = SiteIdentity(user_agent=FIREFOX)
    async with client(account, transport=httpx.MockTransport(answer), identity=identity) as http:
        await http.get("/login")
        await http.post("/go", data={"a": "b"}, follow_redirects=True)
        await http.get("https://other.test/x")
        await http.get("/go")
        await http.get("/last")
    login, post, home, other, _, last = seen
    assert login.headers["sec-fetch-site"] == "none" and "referer" not in login.headers
    assert "origin" not in login.headers
    assert post.headers["sec-fetch-site"] == "same-origin"
    assert post.headers["referer"] == "https://site.test/login"
    assert post.headers["origin"] == "https://site.test"
    assert "origin" not in home.headers, "a redirect is followed with a GET, without Origin"
    assert home.headers["referer"] == "https://site.test/login", "the form's page, followed"
    assert other.headers["sec-fetch-site"] == "cross-site"
    assert other.headers["referer"] == "https://site.test/home"
    assert last.headers["referer"] == "https://other.test/x", "a redirect is not a page"
    names = [k for k, _ in login.headers.raw]
    assert names[:4] == [b"Host", b"User-Agent", b"Accept", b"Accept-Encoding"], "Firefox's"

    seen.clear()
    async with client(account, transport=httpx.MockTransport(answer)) as http:
        await http.get("/login")
        await http.get("/home")
    assert not any("sec-fetch-site" in r.headers or "referer" in r.headers for r in seen), (
        "tm's own identity sends only what it is"
    )


async def test_the_headers_sent_over_http(api: httpx.AsyncClient) -> None:
    saved = await api.put(
        "/api/v1/site-identity",
        json={"user_agent": FIREFOX, "extra_headers": "DNT: 1\n\n  Sec-GPC: 1  "},
    )
    body = saved.json()
    assert body["extra_headers"] == "DNT: 1\nSec-GPC: 1"
    assert body["headers"][0] == ["User-Agent", FIREFOX]
    assert body["headers"][-2:] == [["DNT", "1"], ["Sec-GPC", "1"]]
    refused = await api.put("/api/v1/site-identity", json={"extra_headers": "Cookie: a=b"})
    assert refused.status_code == 422 and "set by tm itself" in refused.text


def test_the_browser_identity_from_the_command_line(tmp_path) -> None:
    runner = CliRunner()
    config = tmp_path / "config.yaml"
    config.write_text(f"database:\n  path: {tmp_path / 'tm.db'}\nlog:\n  level: error\n")

    def tm(*args: str):
        return runner.invoke(app, ["--config", str(config), *args])

    assert tm("migrate").exit_code == 0
    made = tm("tracker", "browser", "set", "--user-agent", CHROME, "-H", "DNT: 1", "-H", "X-A: b")
    assert made.exit_code == 0, made.output
    assert "extra headers: 2" in made.stdout
    shown = tm("tracker", "browser", "show").stdout
    assert "headers sent:" in shown and '  sec-ch-ua-platform: "Windows"' in shown
    assert shown.rstrip().endswith("X-A: b")
    refused = tm("tracker", "browser", "set", "-H", "Host: x")
    assert refused.exit_code != 0 and "set by tm itself" in refused.output


async def test_a_captcha_is_not_attempted(store: Store, tracker: int) -> None:
    site = FakeUnit3d()
    site.captcha = True
    await unit3d_account(store, tracker, "password", "pw")
    with pytest.raises(SiteError, match="paste a session cookie") as caught:
        await SiteStats(store, transport=site.transport(), login_delay=DELAY).refresh(tracker)
    assert caught.value.reason == "captcha" and site.posted == {}, "nothing was posted"


async def test_unit3d_two_step(store: Store, tracker: int) -> None:
    site = FakeUnit3d()
    site.two_step = True
    await unit3d_account(store, tracker, "password", "pw")
    with pytest.raises(SiteError) as caught:
        await SiteStats(store, transport=site.transport(), login_delay=DELAY).refresh(tracker)
    assert caught.value.reason == "two_factor"


async def test_unit3d_with_a_pasted_cookie(store: Store, tracker: int) -> None:
    site = FakeUnit3d()
    site.sessions.add("pasted")
    await unit3d_account(store, tracker, "cookie", "laravel_session=pasted; other=1")
    stats = await SiteStats(store, transport=site.transport(), login_delay=DELAY).refresh(tracker)
    assert stats.ratio == 3.0 and site.logins == 0

    site.sessions.clear()
    with pytest.raises(SiteError, match="paste a fresh one"):
        await SiteStats(store, transport=site.transport(), login_delay=DELAY).refresh(tracker)


async def test_a_theme_that_renamed_the_classes(store: Store, tracker: int) -> None:
    site = FakeUnit3d()
    site.theme = TITLED_BAR
    await unit3d_account(store, tracker, "password", "pw")
    stats = await SiteStats(store, transport=site.transport(), login_delay=DELAY).refresh(tracker)
    assert (stats.uploaded, stats.downloaded) == (2 * TIB, 0)
    assert stats.ratio is None, "infinite: nothing downloaded"


async def test_the_wrong_engine_is_said_plainly(store: Store, tracker: int) -> None:
    """A Gazelle site read as UNIT3D: no login form where UNIT3D has one."""
    await store.set_tracker_account(
        tracker,
        engine="unit3d",
        base_url="https://gz.test",
        auth="password",
        username="me",
        secret_value="pw",
    )
    with pytest.raises(SiteError, match="is this a UNIT3D site") as caught:
        await SiteStats(store, transport=FakeGazelle().transport(), login_delay=DELAY).refresh(
            tracker
        )
    assert caught.value.reason == "parse"


# ── XBTIT ────────────────────────────────────────────────────────────────


async def xbtit_account(store: Store, tracker: int, auth: str, value: str) -> None:
    await store.set_tracker_account(
        tracker,
        engine="xbtit",
        base_url="https://xbtit.test",
        auth=auth,
        username="me",
        secret_value=value,
    )


def test_xbtit_figures_are_read_from_labelled_text() -> None:
    """Labels in English or French, a value within a cell or two; a site
    total is never taken for yours, and a menu's "Upload" is no figure."""
    from tests.fake_sites import XBTIT_HOME, XBTIT_USERCP
    from tm.sites.xbtit import figures

    assert figures(XBTIT_HOME) == {"uploaded": "12.34 GB", "downloaded": "6.17 GB", "ratio": "2.00"}
    assert figures(XBTIT_USERCP) == {
        "uploaded": "1,50 To",
        "downloaded": "750,00 Go",
        "ratio": "2,05",
        "bonus": "1 234,5",
        "seeding": "42",
        "leeching": "1",
    }


async def test_xbtit_logs_in_through_its_form(store: Store, tracker: int) -> None:
    site = FakeXbtit()
    await xbtit_account(store, tracker, "password", "pw")
    stats = await SiteStats(store, transport=site.transport(), login_delay=0).refresh(tracker)
    assert (site.posted["uid"], site.posted["pwd"]) == ("me", "pw"), "its own field names"
    assert site.posted["returnto"] == "index.php", "and the form's other fields"
    # The control panel's figures win over the home page's.
    assert (stats.uploaded, stats.downloaded) == (round(1.5 * TIB), 750 * GIB)
    assert (stats.ratio, stats.bonus, stats.seeding, stats.leeching) == (2.05, 1234.5, 42, 1)
    assert (stats.required_ratio, stats.buffer, stats.hit_and_runs) == (None, None, None)

    await SiteStats(store, transport=site.transport(), login_delay=0).refresh(tracker)
    assert site.logins == 1, "the session is reused"


async def test_xbtit_home_page_alone(store: Store, tracker: int) -> None:
    """A control panel without figures: the home page's user block, still
    not the site totals above it."""
    site = FakeXbtit()
    site.usercp = '<a href="index.php?page=logout">x</a><p>Settings</p>'
    await xbtit_account(store, tracker, "password", "pw")
    stats = await SiteStats(store, transport=site.transport(), login_delay=0).refresh(tracker)
    assert (stats.uploaded, stats.ratio) == (round(12.34 * GIB), 2.0)


async def test_xbtit_refusals_say_why(store: Store, tracker: int) -> None:
    await xbtit_account(store, tracker, "password", "wrong")
    with pytest.raises(SiteError, match="Wrong username or password") as caught:
        await SiteStats(store, transport=FakeXbtit().transport(), login_delay=0).refresh(tracker)
    assert caught.value.reason == "auth"

    site = FakeXbtit()
    site.security_code = True
    await xbtit_account(store, tracker, "password", "pw")
    with pytest.raises(SiteError, match="security code") as caught:
        await SiteStats(store, transport=site.transport(), login_delay=0).refresh(tracker)
    assert caught.value.reason == "captcha" and site.posted == {}


async def test_xbtit_with_a_pasted_cookie(store: Store, tracker: int) -> None:
    site = FakeXbtit()
    site.sessions.add("pasted")
    await xbtit_account(store, tracker, "cookie", "Cookie: uid=5; pass=pasted")
    stats = await SiteStats(store, transport=site.transport(), login_delay=0).refresh(tracker)
    assert stats.ratio == 2.05 and site.logins == 0

    site.sessions.clear()
    with pytest.raises(SiteError, match="paste a fresh one"):
        await SiteStats(store, transport=site.transport(), login_delay=0).refresh(tracker)


async def test_xbtit_without_figures_says_so(store: Store, tracker: int) -> None:
    site = FakeXbtit()
    site.home = site.usercp = '<a href="index.php?page=logout">x</a><p>Welcome</p>'
    await xbtit_account(store, tracker, "password", "pw")
    with pytest.raises(SiteError, match="theme puts them elsewhere") as caught:
        await SiteStats(store, transport=site.transport(), login_delay=0).refresh(tracker)
    assert caught.value.reason == "parse"


async def test_a_bot_check_is_named(store: Store, tracker: int) -> None:
    """A 403 from Cloudflare in front of the site says so, and what can
    still work; it is not blamed on the site or the password."""
    site = FakeXbtit()
    site.guard = "cloudflare"
    await xbtit_account(store, tracker, "password", "pw")
    with pytest.raises(SiteError) as caught:
        await SiteStats(store, transport=site.transport(), login_delay=0).refresh(tracker)
    assert caught.value.reason == "blocked"
    assert "Cloudflare" in str(caught.value) and "cf_clearance" in str(caught.value)


async def test_a_browser_identity_sends_what_the_browser_would(store: Store, tracker: int) -> None:
    """A firewall refusing requests without a browser's navigation headers
    lets the same login through once tm presents as a browser — and the
    refusal quotes the page's title meanwhile."""
    from tm.models import SiteIdentity

    site = FakeXbtit()
    site.guard = "waf"
    await xbtit_account(store, tracker, "password", "pw")
    with pytest.raises(
        SiteError, match="the login page answered HTTP 403: 403 Forbidden - Access denied"
    ):
        await SiteStats(store, transport=site.transport(), login_delay=0).refresh(tracker)

    await store.set_site_identity(
        SiteIdentity(
            user_agent="Mozilla/5.0 (X11; Linux x86_64; rv:150.0) Gecko/20100101 Firefox/150.0"
        )
    )
    stats = await SiteStats(store, transport=site.transport(), login_delay=0).refresh(tracker)
    assert stats.ratio == 2.05
    assert site.referer == "https://xbtit.test/index.php?page=login", "the form's own page"


# ── Through FlareSolverr ─────────────────────────────────────────────────


async def solved_account(store: Store, tracker: int, *, via: bool = True) -> None:
    await store.set_tracker_account(
        tracker,
        engine="xbtit",
        base_url="https://xbtit.test",
        auth="password",
        username="me",
        secret_value="pw",
        via_flaresolverr=via,
    )


async def test_a_site_behind_cloudflare_is_read_through_flaresolverr(
    store: Store, tracker: int
) -> None:
    site = FakeXbtit()
    site.guard = "cloudflare"
    solver = FakeFlareSolverr(site)
    await store.set_flaresolverr_url(FakeFlareSolverr.URL)
    await solved_account(store, tracker)

    worker = SiteStats(store, transport=solver.transport(), login_delay=0)
    stats = await worker.refresh(tracker)
    assert (stats.ratio, stats.seeding) == (2.05, 42), "logged in and read, through its browser"
    assert site.refused == 0, "nothing went to the site directly"
    assert solver.commands[0] == "sessions.create" and len(solver.destroyed) == 1
    assert "request.post" in solver.commands, "the login went through it too"

    await worker.refresh(tracker)
    assert site.logins == 1, "the session kept is reused, through a new FlareSolverr session"


async def test_without_flaresolverr_cloudflare_points_to_it(store: Store, tracker: int) -> None:
    site = FakeXbtit()
    site.guard = "cloudflare"
    await solved_account(store, tracker, via=False)
    with pytest.raises(SiteError, match="through FlareSolverr") as caught:
        await SiteStats(store, transport=site.transport(), login_delay=0).refresh(tracker)
    assert caught.value.reason == "blocked"


async def test_flaresolverr_unset_or_failing_is_said(store: Store, tracker: int) -> None:
    site = FakeXbtit()
    site.guard = "cloudflare"
    solver = FakeFlareSolverr(site)
    await solved_account(store, tracker)
    worker = SiteStats(store, transport=solver.transport(), login_delay=0)
    with pytest.raises(SiteError, match="address is not set"):
        await worker.refresh(tracker)

    await store.set_flaresolverr_url(FakeFlareSolverr.URL)
    solver.fail = True
    with pytest.raises(SiteError, match="Error solving the challenge") as caught:
        await worker.refresh(tracker)
    assert caught.value.reason == "blocked"
    assert solver.destroyed, "its browser session is closed all the same"


async def test_going_through_flaresolverr_or_not_drops_the_session(
    store: Store, tracker: int
) -> None:
    await solved_account(store, tracker, via=False)
    await store.save_site_session(tracker, {"pass": "direct"})
    await store.set_tracker_account(
        tracker,
        engine="xbtit",
        base_url="https://xbtit.test",
        auth="password",
        username="me",
        via_flaresolverr=True,
    )
    account = await store.get_tracker_account(tracker, open_secrets=True)
    assert account.via_flaresolverr and account.session == {} and account.secret == "pw"


async def test_a_torrent_cannot_come_through_flaresolverr(store: Store, tracker: int) -> None:
    await store.set_tracker_account(
        tracker,
        engine="unit3d",
        base_url="https://unit3d.test",
        auth="password",
        username="me",
        secret_value="pw",
        via_flaresolverr=True,
    )
    with pytest.raises(SiteError, match="pages, not files"):
        await SiteStats(store).fetch_torrent(tracker, "123")


async def test_flaresolverr_over_http(api: httpx.AsyncClient, monkeypatch) -> None:
    import tm.api.routes as routes
    from tm.sites.flaresolverr import FlareSolverr

    solver = FakeFlareSolverr(FakeXbtit())
    monkeypatch.setattr(
        routes, "FlareSolverr", lambda url: FlareSolverr(url, transport=solver.transport())
    )
    assert (await api.get("/api/v1/flaresolverr")).json() == {"url": ""}
    tested = await api.post("/api/v1/flaresolverr/test", json={"url": FakeFlareSolverr.URL + "/"})
    assert tested.json() == {"url": FakeFlareSolverr.URL, "version": "3.3.21"}
    saved = await api.put("/api/v1/flaresolverr", json={"url": FakeFlareSolverr.URL})
    assert saved.json() == {"url": FakeFlareSolverr.URL}
    assert (await api.post("/api/v1/flaresolverr/test", json={})).json()["version"] == "3.3.21"

    monkeypatch.setattr(
        routes,
        "FlareSolverr",
        lambda url: FlareSolverr(
            url, transport=httpx.MockTransport(lambda r: httpx.Response(404, text="nope"))
        ),
    )
    refused = await api.post("/api/v1/flaresolverr/test", json={"url": "http://elsewhere.test"})
    assert refused.status_code == 502 and "no FlareSolverr" in refused.json()["error"]["message"]


def test_flaresolverr_from_the_command_line(tmp_path, monkeypatch) -> None:
    """Set only once a FlareSolverr answers there."""
    import tm.cli.tracker as cli_tracker
    from tm.sites.flaresolverr import FlareSolverr

    solver = FakeFlareSolverr(FakeXbtit())
    monkeypatch.setattr(
        cli_tracker, "FlareSolverr", lambda url: FlareSolverr(url, transport=solver.transport())
    )
    runner = CliRunner()
    config = tmp_path / "config.yaml"
    config.write_text(f"database:\n  path: {tmp_path / 'tm.db'}\nlog:\n  level: error\n")

    def tm(*args: str):
        return runner.invoke(app, ["--config", str(config), *args])

    assert tm("migrate").exit_code == 0
    assert tm("tracker", "flaresolverr", "show").stdout.strip() == "not set"
    made = tm("tracker", "flaresolverr", "set", FakeFlareSolverr.URL)
    assert made.exit_code == 0, made.output
    assert made.stdout.strip() == f"FlareSolverr 3.3.21 at {FakeFlareSolverr.URL}"
    assert tm("tracker", "flaresolverr", "show").stdout.strip() == FakeFlareSolverr.URL
    assert tm("tracker", "flaresolverr", "set", "").stdout.strip() == "FlareSolverr unset"


async def test_accounts_survive_the_engine_list_growing(tmp_path, monkeypatch) -> None:
    """Migrations 0012 and 0014 rebuild tracker_accounts, to admit XBTIT
    and then any engine; the accounts already there come through, secret
    and all."""
    from tm.store import base

    real = base.load_migrations
    key = secret.Box(secret.generate_key())
    monkeypatch.setattr(base, "load_migrations", lambda: [m for m in real() if m.version < 12])
    path = str(tmp_path / "tm.db")
    async with await Store.open(path, box=key) as st:
        tracker = await st.upsert_tracker(Tracker(slug="u", name="U"))
        # As an account was written before 0012: today's code knows columns
        # that schema does not have.
        await st.execute(
            """INSERT INTO tracker_accounts (tracker_id, engine, base_url, auth, username, secret_enc)
               VALUES (?, 'unit3d', 'https://u.test', 'password', 'me', ?)""",
            (tracker, key.seal("pw", secret.ad("tracker-account", tracker))),
        )
        with pytest.raises(sqlite3.IntegrityError):
            await st.execute("UPDATE tracker_accounts SET engine = 'xbtit'")

    monkeypatch.setattr(base, "load_migrations", real)
    async with await Store.open(path, box=key) as st:
        account = await st.get_tracker_account(tracker, open_secrets=True)
        assert (account.engine, account.username, account.secret) == ("unit3d", "me", "pw")
        await st.set_tracker_account(
            tracker, engine="xbtit", base_url="https://x.test", auth="password", username="me"
        )
        # Since 0014 the store checks an engine's ways in; the table still
        # refuses a way in nobody knows.
        with pytest.raises(InvalidError, match="xbtit logs in with password or cookie"):
            await st.set_tracker_account(
                tracker, engine="xbtit", base_url="https://x.test", auth="api_key", secret_value="k"
            )
        with pytest.raises(sqlite3.IntegrityError):
            await st.execute("UPDATE tracker_accounts SET auth = 'magic'")


# ── The daily pass ───────────────────────────────────────────────────────


async def test_the_pass_reads_what_is_due_once_a_day(store: Store, tracker: int) -> None:
    site = FakeGazelle()
    worker = SiteStats(store, transport=site.transport(), login_delay=DELAY)
    await gazelle_account(store, tracker, "password", "pw")
    other = await store.upsert_tracker(Tracker(slug="off", name="Off"))
    await store.set_tracker_account(
        other,
        engine="gazelle",
        base_url="https://gz.test",
        auth="api_key",
        secret_value="k",
        enabled=False,
    )

    assert await worker.once() == 1, "the disabled one is skipped"
    assert await worker.once() == 0, "read today: not due"
    await store.execute("UPDATE tracker_accounts SET last_attempt_at = ?", (now() - 25 * 3600,))
    assert await worker.once() == 1


async def test_a_failure_waits_a_day_too(store: Store, tracker: int) -> None:
    """A refused password is not retried every quarter hour."""
    await gazelle_account(store, tracker, "password", "nope")
    worker = SiteStats(store, transport=FakeGazelle().transport(), login_delay=DELAY)
    assert await worker.once() == 1
    assert await worker.once() == 0


async def test_the_tracker_list_carries_the_latest_reading(store: Store, tracker: int) -> None:
    await gazelle_account(store, tracker, "api_key", "key-123")
    await SiteStats(store, transport=FakeGazelle().transport(), login_delay=DELAY).refresh(tracker)
    listed = await store.get_tracker("site")
    assert listed.site_stats is not None and listed.site_stats.ratio == 2.0
    assert listed.account is not None and listed.account.engine == "gazelle"
    assert listed.account.secret == "", "the list never opens secrets"


async def test_every_trackers_readings_for_the_charts(store: Store, tracker: int) -> None:
    from tm.models import TrackerStats

    other = await store.upsert_tracker(Tracker(slug="another", name="Another"))
    day = 86400
    t = now()
    for at, ratio in ((t - 100 * day, 0.5), (t - 2 * day, 1.0), (t - day, 1.5)):
        await store.record_site_stats(tracker, TrackerStats(at=at, ratio=ratio, required_ratio=0.6))
    await store.record_site_stats(other, TrackerStats(at=t, ratio=3.0))

    series = await store.site_stats_since(t - 90 * day)
    assert [(slug, [r.ratio for r in readings]) for slug, _, readings in series] == [
        ("another", [3.0]),
        ("site", [1.0, 1.5]),
    ], "by name, oldest first, within the window"


# ── Over HTTP ────────────────────────────────────────────────────────────


@pytest.fixture
async def site() -> FakeGazelle:
    return FakeGazelle()


@pytest.fixture
async def api(store: Store, site: FakeGazelle):
    cfg = Config()
    cfg.security.cookie_secure = False
    cfg.metrics.enabled = False
    manager = tm_auth.Manager(store, cfg.security)
    await manager.set_password("admin", PASSWORD)
    hub, pool = Hub(start_revision=store.revision), Pool()
    deps = Deps(
        store=store,
        auth=manager,
        hub=hub,
        clients=pool,
        config=cfg,
        version="test",
        started=datetime.now(),
        actions=Dispatcher(store, pool, hub, cfg.actions, cfg.poll),
        sites=SiteStats(store, hub, transport=site.transport(), login_delay=DELAY),
    )
    transport = httpx.ASGITransport(app=create_app(deps))
    async with httpx.AsyncClient(transport=transport, base_url="http://tm.test") as c:
        await c.post("/api/v1/auth/login", json={"username": "admin", "password": PASSWORD})
        c.headers["X-CSRF-Token"] = c.cookies[tm_auth.CSRF_COOKIE]
        yield c


async def test_the_account_over_http(api: httpx.AsyncClient, tracker: int) -> None:
    assert (await api.get("/api/v1/trackers/site/account")).status_code == 404
    saved = await api.put(
        "/api/v1/trackers/site/account",
        json={
            "engine": "gazelle",
            "base_url": "https://gz.test",
            "auth": "api_key",
            "secret": "key-123",
        },
    )
    assert saved.status_code == 200, saved.text
    assert "key-123" not in saved.text and saved.json()["has_secret"]
    assert "key-123" not in (await api.get("/api/v1/trackers/site/account")).text
    assert "key-123" not in (await api.get("/api/v1/trackers")).text

    read = await api.post("/api/v1/trackers/site/account/refresh")
    assert read.status_code == 200, read.text
    assert read.json()["ratio"] == 2.0
    history = (await api.get("/api/v1/trackers/site/stats")).json()["items"]
    assert [h["ratio"] for h in history] == [2.0]
    listed = (await api.get("/api/v1/trackers/site")).json()
    assert listed["site_stats"]["ratio"] == 2.0 and listed["account"]["last_success_at"]

    # A blank secret keeps the stored one.
    kept = await api.put(
        "/api/v1/trackers/site/account",
        json={"engine": "gazelle", "base_url": "https://gz.test", "auth": "api_key", "secret": ""},
    )
    assert kept.status_code == 200
    assert (await api.post("/api/v1/trackers/site/account/refresh")).status_code == 200

    assert (await api.delete("/api/v1/trackers/site/account")).status_code == 200
    assert (await api.get("/api/v1/trackers/site/stats")).json()["items"], "readings stay"


async def test_every_trackers_readings_over_http(
    api: httpx.AsyncClient, store: Store, tracker: int
) -> None:
    from tm.models import TrackerStats

    await store.record_site_stats(tracker, TrackerStats(at=now() - 86400, ratio=1.25))
    await store.record_site_stats(tracker, TrackerStats(at=now() - 200 * 86400, ratio=0.1))
    body = (await api.get("/api/v1/site-stats", params={"days": 30})).json()
    assert [(k["slug"], [r["ratio"] for r in k["readings"]]) for k in body["items"]] == [
        ("site", [1.25])
    ]


async def test_a_refusal_over_http_is_a_502_saying_why(
    api: httpx.AsyncClient, tracker: int
) -> None:
    await api.put(
        "/api/v1/trackers/site/account",
        json={
            "engine": "gazelle",
            "base_url": "https://gz.test",
            "auth": "api_key",
            "secret": "bad",
        },
    )
    response = await api.post("/api/v1/trackers/site/account/refresh")
    assert response.status_code == 502
    assert response.json()["error"]["message"] == "the API key was refused"
    assert (await api.get("/api/v1/trackers/site/account")).json()["last_error"]


# ── The commands ─────────────────────────────────────────────────────────


def test_the_commands(tmp_path, monkeypatch) -> None:
    runner = CliRunner()
    config = tmp_path / "config.yaml"
    config.write_text(f"database:\n  path: {tmp_path / 'tm.db'}\nlog:\n  level: error\n")

    def tm(*args: str, stdin: str = ""):
        return runner.invoke(app, ["--config", str(config), *args], input=stdin)

    assert tm("migrate").exit_code == 0
    assert (
        tm("tracker", "add", "gz", "--name", "GZ", "--site-url", "https://gz.test").exit_code == 0
    )
    made = tm(
        "tracker",
        "account",
        "set",
        "gz",
        "--engine",
        "gazelle",
        "--auth",
        "api_key",
        stdin="key-123\n",
    )
    assert made.exit_code == 0, made.output
    assert "https://gz.test" in made.stdout, "the tracker's site is the default"
    shown = tm("-o", "json", "tracker", "account", "show", "gz")
    assert "key-123" not in shown.stdout and json.loads(shown.stdout)["engine"] == "gazelle"

    site = FakeGazelle()
    real = SiteStats.__init__

    def with_fake(self, store, hub=None, *, transport=None, login_delay=None):
        real(self, store, hub, transport=site.transport(), login_delay=DELAY)

    monkeypatch.setattr(SiteStats, "__init__", with_fake)
    read = tm("-o", "json", "tracker", "account", "refresh", "gz")
    assert read.exit_code == 0, read.output
    assert json.loads(read.stdout)[0]["ratio"] == 2.0
    assert json.loads(tm("-o", "json", "tracker", "stats", "gz").stdout)[0]["bonus"] == 1234

    assert (
        tm(
            "tracker",
            "account",
            "set",
            "gz",
            "--engine",
            "gazelle",
            "--auth",
            "api_key",
            stdin="wrong\n",
        ).exit_code
        == 0
    )
    assert tm("tracker", "account", "refresh", "gz").exit_code == EXIT_AUTH
    assert tm("tracker", "account", "remove", "gz").exit_code == 0
    assert tm("tracker", "account", "show", "gz").exit_code == EXIT_CONFIG


async def test_forgetting_an_account_that_is_not_there(store: Store, tracker: int) -> None:
    with pytest.raises(NotFoundError):
        await store.delete_tracker_account(tracker)


# ── MyAnonamouse ─────────────────────────────────────────────────────────


async def mam_account(store: Store, tracker: int, value: str = "pasted-mam-id") -> None:
    await store.set_tracker_account(
        tracker,
        engine="mam",
        base_url="https://www.myanonamouse.test",
        auth="cookie",
        secret_value=value,
    )


async def test_mam_is_read_with_its_mam_id(store: Store, tracker: int) -> None:
    site = FakeMam()
    await mam_account(store, tracker)
    stats = await SiteStats(store, transport=site.transport()).refresh(tracker)
    assert (stats.uploaded, stats.downloaded, stats.ratio) == (3 * TIB, 2 * TIB, 1.5)
    assert (stats.bonus, stats.user_class) == (9269, "Power User")
    assert (stats.seeding, stats.leeching, stats.hit_and_runs) == (45, 1, 1)
    assert site.seen == ["pasted-mam-id"]


async def test_mam_keeps_the_mam_id_each_answer_sets(store: Store, tracker: int) -> None:
    site = FakeMam(rotating=True)
    await mam_account(store, tracker)
    worker = SiteStats(store, transport=site.transport())
    await worker.refresh(tracker)
    await worker.refresh(tracker)
    assert site.seen == ["pasted-mam-id", "fresh%2B1"], "the fresh one, as set"
    account = await store.get_tracker_account(tracker, open_secrets=True)
    assert account.session == {"mam_id": "fresh%2B2"}


async def test_mam_falls_back_to_the_pasted_mam_id(store: Store, tracker: int) -> None:
    site = FakeMam()
    await mam_account(store, tracker)
    await store.save_site_session(tracker, {"mam_id": "long-gone"})
    stats = await SiteStats(store, transport=site.transport()).refresh(tracker)
    assert stats.ratio == 1.5 and site.seen == ["long-gone", "pasted-mam-id"]


async def test_a_refused_mam_id_says_where_sessions_are_made(store: Store, tracker: int) -> None:
    site = FakeMam(mam_id="another")
    await mam_account(store, tracker)
    with pytest.raises(SiteError, match="Preferences → Security") as caught:
        await SiteStats(store, transport=site.transport()).refresh(tracker)
    assert caught.value.reason == "auth"


async def test_mam_with_nothing_downloaded_has_no_ratio(store: Store, tracker: int) -> None:
    site = FakeMam()
    site.downloaded, site.summary = 0, {}
    await mam_account(store, tracker)
    stats = await SiteStats(store, transport=site.transport()).refresh(tracker)
    assert stats.ratio is None and stats.uploaded == 3 * TIB
    assert (stats.seeding, stats.leeching, stats.hit_and_runs) == (None, None, None)


@pytest.mark.parametrize(
    "pasted",
    ["pasted-mam-id", " mam_id=pasted-mam-id ", "Cookie: uid=1; mam_id=pasted-mam-id; x=y"],
)
def test_a_mam_id_is_pasted_alone_or_as_a_cookie(pasted: str) -> None:
    from tm.sites.mam import mam_cookie

    assert mam_cookie(pasted) == "pasted-mam-id"


def test_pasted_cookies_without_a_mam_id_are_refused() -> None:
    from tm.sites.mam import mam_cookie

    with pytest.raises(SiteError, match="no mam_id"):
        mam_cookie("uid=1; pass=2")


async def test_mam_takes_only_a_mam_id(store: Store, tracker: int) -> None:
    with pytest.raises(InvalidError, match="mam logs in with cookie"):
        await store.set_tracker_account(
            tracker,
            engine="mam",
            base_url="https://www.myanonamouse.test",
            auth="password",
            username="me",
            secret_value="pw",
        )


# ── A tracker's own browser identity ─────────────────────────────────────


async def test_a_tracker_can_present_its_own_identity(store: Store, tracker: int) -> None:
    """Its own identity wins over the common one — tm's own name included
    — and going back to the common one follows it again."""
    from tm.models import SiteIdentity

    await store.set_site_identity(SiteIdentity(user_agent=FIREFOX, accept_language="fr"))
    site = FakeUnit3d()
    await unit3d_account(store, tracker, "password", "pw")
    worker = SiteStats(store, transport=site.transport(), login_delay=DELAY)

    await store.set_account_identity(tracker, SiteIdentity(user_agent=CHROME))
    await worker.refresh(tracker)
    assert set(site.seen) == {(CHROME, "")}, "its own, all of it: no common language"

    site.seen.clear()
    await store.set_account_identity(tracker, SiteIdentity())
    await worker.refresh(tracker)
    assert {ua for ua, _ in site.seen} == {f"torrent-manager/{__version__}"}

    site.seen.clear()
    await store.set_account_identity(tracker, None)
    await worker.refresh(tracker)
    assert set(site.seen) == {(FIREFOX, "fr")}


async def test_changing_the_identity_drops_the_session(store: Store, tracker: int) -> None:
    from tm.models import SiteIdentity

    await unit3d_account(store, tracker, "password", "pw")
    await store.save_site_session(tracker, {"laravel_session": "s"})
    same = await store.set_account_identity(tracker, None)
    assert (await store.get_tracker_account(tracker, open_secrets=True)).session, "unchanged"
    assert same.identity is None

    own = await store.set_account_identity(tracker, SiteIdentity(user_agent=CHROME))
    assert own.identity == SiteIdentity(user_agent=CHROME)
    assert not (await store.get_tracker_account(tracker, open_secrets=True)).session

    await unit3d_account(store, tracker, "password", "pw")
    kept = await store.get_tracker_account(tracker)
    assert kept.identity == SiteIdentity(user_agent=CHROME), "saving the account keeps it"


async def test_a_tracker_identity_is_checked_and_needs_an_account(
    store: Store, tracker: int
) -> None:
    from tm.models import SiteIdentity

    with pytest.raises(NotFoundError):
        await store.set_account_identity(tracker, SiteIdentity())
    await unit3d_account(store, tracker, "password", "pw")
    with pytest.raises(InvalidError, match="set by tm itself"):
        await store.set_account_identity(tracker, SiteIdentity(extra_headers="Cookie: a=b"))


async def test_a_tracker_identity_over_http(api: httpx.AsyncClient, tracker: int) -> None:
    await api.put("/api/v1/site-identity", json={"user_agent": FIREFOX, "accept_language": "fr"})
    assert (await api.get("/api/v1/trackers/site/account/identity")).status_code == 404
    await api.put(
        "/api/v1/trackers/site/account",
        json={"engine": "gazelle", "base_url": "https://gz.test", "auth": "api_key", "secret": "k"},
    )
    common = (await api.get("/api/v1/trackers/site/account/identity")).json()
    assert common["own"] is False and common["user_agent"] == FIREFOX
    assert set(common["presets"]) == {"firefox", "chrome"}

    own = await api.put(
        "/api/v1/trackers/site/account/identity",
        json={"own": True, "user_agent": CHROME, "extra_headers": "DNT: 1"},
    )
    body = own.json()
    assert body["own"] is True and body["accept_language"] == ""
    assert body["headers"][0][0] == "sec-ch-ua" and body["headers"][-1] == ["DNT", "1"]
    account = (await api.get("/api/v1/trackers/site/account")).json()
    assert account["identity"]["user_agent"] == CHROME

    back = await api.put(
        "/api/v1/trackers/site/account/identity", json={"own": False, "user_agent": CHROME}
    )
    assert back.json()["own"] is False and back.json()["user_agent"] == FIREFOX
    refused = await api.put(
        "/api/v1/trackers/site/account/identity", json={"extra_headers": "Host: x"}
    )
    assert refused.status_code == 422


def test_a_tracker_identity_from_the_command_line(tmp_path) -> None:
    from tm.sites import PRESETS

    runner = CliRunner()
    config = tmp_path / "config.yaml"
    config.write_text(f"database:\n  path: {tmp_path / 'tm.db'}\nlog:\n  level: error\n")

    def tm(*args: str):
        return runner.invoke(app, ["--config", str(config), *args], input="cookie=1\n")

    assert tm("migrate").exit_code == 0
    assert tm("tracker", "add", "u3", "--name", "U3", "--site-url", "https://u.test").exit_code == 0
    made = tm("tracker", "account", "set", "u3", "--engine", "unit3d", "--auth", "cookie")
    assert made.exit_code == 0, made.output
    assert tm("tracker", "browser", "set", "--preset", "firefox").exit_code == 0

    shown = tm("tracker", "account", "identity", "u3").stdout
    assert "identity:        common" in shown and PRESETS["firefox"] in shown
    chrome = tm("tracker", "account", "identity", "u3", "--preset", "chrome", "-H", "DNT: 1")
    assert chrome.exit_code == 0, chrome.output
    assert "identity:        its own" in chrome.stdout and "sec-ch-ua:" in chrome.stdout
    tms = tm("tracker", "account", "identity", "u3", "--own").stdout
    assert f"torrent-manager/{__version__} (tm's own)" in tms
    back = tm("tracker", "account", "identity", "u3", "--common").stdout
    assert "identity:        common" in back and PRESETS["firefox"] in back
    assert tm("tracker", "account", "identity", "u3", "--preset", "opera").exit_code != 0
    assert tm("tracker", "account", "identity", "u3", "--common", "--own").exit_code != 0


async def test_a_reading_typed_in_by_hand(api: httpx.AsyncClient, tracker: int) -> None:
    computed = await api.post(
        "/api/v1/trackers/site/stats", json={"uploaded": 3 * GIB, "downloaded": 2 * GIB}
    )
    assert computed.status_code == 200, computed.text
    assert computed.json()["ratio"] == 1.5 and computed.json()["at"] > 0

    dated = await api.post(
        "/api/v1/trackers/site/stats",
        json={"at": now() - 10 * 86400, "ratio": 0.9, "required_ratio": 0.6},
    )
    assert dated.status_code == 200, dated.text
    history = (await api.get("/api/v1/trackers/site/stats")).json()["items"]
    assert [h["ratio"] for h in history] == [1.5, 0.9]
    assert (await api.get("/api/v1/trackers/site")).json()["site_stats"]["ratio"] == 1.5

    for bad in ({}, {"ratio": -1}, {"uploaded": GIB}, {"ratio": 1, "at": now() + 7 * 86400}):
        assert (await api.post("/api/v1/trackers/site/stats", json=bad)).status_code == 422, bad


async def test_a_hand_typed_reading_is_projected_with_the_traffic_since(
    store: Store, tracker: int
) -> None:
    from tm.store.history import RollupPoint

    base = (now() // 3600) * 3600 - 10 * 3600
    await store.record_site_stats(
        tracker,
        TrackerStats(at=base + 60, uploaded=10 * GIB, downloaded=5 * GIB, ratio=2.0),
        from_site=False,
    )
    # Running totals: two rises, then a removed torrent lowers them.
    for i, (up, down) in enumerate([(100, 50), (102, 51), (90, 40), (91, 40)]):
        await store.write_rollup_at(
            "tracker",
            tracker,
            base + i * 3600,
            RollupPoint(uploaded=up * GIB, downloaded=down * GIB),
        )
    listed = {t.id: t for t in await store.list_trackers()}[tracker]
    estimate = listed.ratio_estimate
    assert estimate is not None and listed.site_stats is not None and listed.site_stats.manual
    assert (estimate.gained_uploaded, estimate.gained_downloaded) == (3 * GIB, GIB)
    assert estimate.ratio == round(13 / 6, 3)

    # A reading from the site, or one with no volumes, is shown as it is.
    await store.record_site_stats(tracker, TrackerStats(at=now(), uploaded=GIB, downloaded=GIB))
    assert {t.id: t for t in await store.list_trackers()}[tracker].ratio_estimate is None
    await store.record_site_stats(tracker, TrackerStats(at=now() + 1, ratio=1.0), from_site=False)
    assert {t.id: t for t in await store.list_trackers()}[tracker].ratio_estimate is None
