"""The pages in a real browser: headless Chromium against a real `tm serve`.

The rest of the suite checks the API and parses the JavaScript, and neither
catches what only happens when a browser runs it. Every bug this file was
written after passed all of those: a page opened by URL loaded no script, the
first route of every page load threw, the torrent filter bar showed on every
page, and every page scrolled sideways on a phone.

Opt-in by nature: it needs Playwright and a Chromium that can start. Without
them every test here skips and says why, so `make check` stays green on a
machine that has neither. To run it:

    .venv/bin/pip install -e '.[browser]'
    .venv/bin/playwright install --with-deps chromium
    make browser
"""

from __future__ import annotations

import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

playwright_api = pytest.importorskip(
    "playwright.sync_api", reason="Playwright is not installed: pip install -e '.[browser]'"
)

pytestmark = pytest.mark.browser

PASSWORD = "browser-check-123"
TM = [sys.executable, "-m", "tm"]

#: (name, path, the view that must be showing)
PAGES = [
    ("overview", "/overview", "overview"),
    ("torrents", "/torrents", "torrents"),
    ("trackers", "/trackers", "trackers"),
    ("content", "/content", "content"),
    ("search", "/search", "search"),
    ("settings", "/settings", "settings"),
    ("settings-library", "/settings/library", "settings"),
    ("settings-tmdb", "/settings/tmdb", "settings"),
    ("settings-images", "/settings/images", "settings"),
    ("settings-trackers", "/settings/trackers", "settings"),
    ("settings-tracker", "/settings/trackers/{tracker}", "settings"),
    ("settings-tracker-account", "/settings/trackers/{read_tracker}/account", "settings"),
    ("settings-tracker-download", "/settings/trackers/{unit3d_tracker}/download", "settings"),
    ("library", "/library", "library"),
    ("library-category", "/library/video", "library"),
    ("library-subcategory", "/library/video/movies", "library"),
    ("library-unsorted", "/library/unsorted", "library"),
    # A deep link opened directly: the page that loaded no script.
    ("library-work", "/library/work/{work}", "library"),
    ("library-work-screenshots", "/library/work/{work}/screenshots", "library"),
    ("library-work-releases", "/library/work/{work}/releases", "library"),
    ("library-work-trackers", "/library/work/{work}/trackers", "library"),
    ("library-work-actions", "/library/work/{work}/actions", "library"),
]
VIEWPORTS = {"desktop": 1280, "phone": 420}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _tm(env: dict[str, str], *args: str, stdin: str = "") -> None:
    result = subprocess.run(
        [*TM, *args], env=env, input=stdin, capture_output=True, text=True, timeout=120
    )
    assert result.returncode == 0, f"tm {' '.join(args)} failed:\n{result.stderr}"


@pytest.fixture(scope="module")
def server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, str]]:
    """A seeded database behind `tm serve --no-poll`: demo instances and
    torrents, films and tv mapped so the library has titles, music and docs
    left Unsorted."""
    root = tmp_path_factory.mktemp("browser")
    port = _free_port()
    env = {
        **os.environ,
        "TM_DATABASE_PATH": str(root / "tm.db"),
        "TM_LOG_LEVEL": "warn",
        "TM_SERVER_LISTEN": f"127.0.0.1:{port}",
        "TM_SECURITY_COOKIE_SECURE": "false",
    }
    _tm(env, "migrate")
    _tm(env, "--yes", "demo", "seed", "--instances", "2", "--torrents", "30")
    _tm(env, "user", "set-password", stdin=f"{PASSWORD}\n{PASSWORD}\n")
    _tm(env, "library", "category", "map", "video/movies", "films")
    _tm(env, "library", "category", "map", "video/series", "tv")
    _tm(env, "library", "sync")
    _describe_a_movie(root / "tm.db")
    read_tracker = _read_a_tracker(root / "tm.db")
    unit3d_tracker = _a_unit3d_account(root / "tm.db")
    _tm(env, "library", "images", "allow", "img.example")

    log = (root / "serve.log").open("w")
    process = subprocess.Popen([*TM, "serve", "--no-poll"], env=env, stdout=log, stderr=log)
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                if httpx.get(f"{base}/login", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            if time.monotonic() > deadline or process.poll() is not None:
                pytest.fail(f"tm serve did not start:\n{(root / 'serve.log').read_text()}")
            time.sleep(0.2)

        with httpx.Client(base_url=base) as client:
            client.post("/api/v1/auth/login", json={"username": "admin", "password": PASSWORD})
            works = client.get("/api/v1/library/works", params={"category": "video/movies"}).json()
            trackers = client.get("/api/v1/trackers").json()["items"]
        assert works["items"], "the mapping filed nothing; the fixture is not what it claims"
        assert trackers, "the demo seeded no trackers"
        yield {
            "base": base,
            "work": str(works["items"][0]["id"]),
            "tracker": trackers[0]["slug"],
            "read_tracker": read_tracker,
            "unit3d_tracker": unit3d_tracker,
        }
    finally:
        process.terminate()
        process.wait(timeout=15)
        log.close()


#: What the described movie's texts hold. The Calewood one is shown first;
#: it tries a script, a javascript: link and an image URL that is not one.
CALEWOOD = (
    "[center][b]Calewood description[/b][/center]\n"
    "[url=javascript:alert(1)]not a link[/url] <script>alert(2)</script> [BDX][FR]\n"
    "[img]javascript:alert(3)[/img]\n"
    "[url=https://img.example/full.png][img]https://img.example/thumb.png[/img][/url]\n"
    "[img]https://img.example/banner.png[/img]\n"
    "[img]https://pics.held.example/held.png[/img] [img]https://cdn.spam.example/spam.png[/img]\n"
    "[table][tr][td][color=#b75ecf]Coloured[/color][/td][td][size=5]Large[/size][/td][/tr][/table]"
)


def _describe_a_movie(db: Path) -> None:
    """Texts on one movie's release, as the Sharewood import leaves them."""
    import sqlite3

    conn = sqlite3.connect(db)
    try:
        (release,) = conn.execute(
            """SELECT r.id FROM releases r
               JOIN works w ON w.id = r.work_id
               JOIN categories c ON c.id = w.subcategory_id
               WHERE c.slug = 'movies' ORDER BY w.title COLLATE NOCASE, w.id LIMIT 1"""
        ).fetchone()
        conn.executemany(
            "INSERT INTO release_texts (release_id, kind, body) VALUES (?, ?, ?)",
            [
                (release, "lacale", CALEWOOD),
                (release, "sharewood", "[i]The Sharewood description[/i]"),
                (release, "nfo", "╔══ THE NFO ══╗"),
            ],
        )
        conn.commit()
    finally:
        conn.close()


def _read_a_tracker(db: Path) -> str:
    """A site account on the second tracker, disabled so nothing is fetched,
    and six daily readings of its ratio: 0.4 climbing to 1.4, 0.6 required."""
    import sqlite3

    conn = sqlite3.connect(db)
    try:
        tracker_id, slug = conn.execute(
            "SELECT id, slug FROM trackers ORDER BY name COLLATE NOCASE, slug LIMIT 1 OFFSET 1"
        ).fetchone()
        conn.execute(
            """INSERT INTO tracker_accounts (tracker_id, engine, base_url, auth, enabled)
               VALUES (?, 'gazelle', 'https://site.example', 'api_key', 0)""",
            (tracker_id,),
        )
        now = int(time.time())
        conn.executemany(
            """INSERT INTO tracker_stats (tracker_id, at, ratio, required_ratio, uploaded, downloaded)
               VALUES (?, ?, ?, 0.6, ?, ?)""",
            [
                (
                    tracker_id,
                    now - (5 - i) * 86400,
                    0.4 + 0.2 * i,
                    (4 + 2 * i) * 1024**3,
                    10 * 1024**3,
                )
                for i in range(6)
            ],
        )
        conn.commit()
        return str(slug)
    finally:
        conn.close()


def _a_unit3d_account(db: Path) -> str:
    """A UNIT3D account on the third tracker, disabled: for the Download
    tab, whose calls the test answers itself."""
    import sqlite3

    conn = sqlite3.connect(db)
    try:
        tracker_id, slug = conn.execute(
            "SELECT id, slug FROM trackers ORDER BY name COLLATE NOCASE, slug LIMIT 1 OFFSET 2"
        ).fetchone()
        conn.execute(
            """INSERT INTO tracker_accounts (tracker_id, engine, base_url, auth, username, enabled)
               VALUES (?, 'unit3d', 'https://unit3d.example', 'password', 'me', 0)""",
            (tracker_id,),
        )
        conn.commit()
        return str(slug)
    finally:
        conn.close()


def _png(width: int, height: int) -> bytes:
    """A plain grey PNG of the given size."""
    import struct
    import zlib

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    raw = b"".join(b"\x00" + b"\x80" * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


@pytest.fixture(scope="module")
def browser() -> Iterator[object]:
    with playwright_api.sync_playwright() as p:
        try:
            launched = p.chromium.launch()
        except playwright_api.Error as err:
            # The first line is Playwright's generic "browser has been
            # closed"; the cause — usually a missing system library — is
            # further down.
            lines = str(err).strip().splitlines()
            cause = next((line for line in lines if "shared librar" in line), lines[0])
            pytest.skip(
                f"Chromium cannot start here ({cause.split('] ')[-1].strip()}). "
                "Run: .venv/bin/playwright install --with-deps chromium"
            )
        yield launched
        launched.close()


def _signed_in(browser: object, server: dict[str, str], width: int) -> tuple[object, list[str]]:
    """A page signed in, collecting every problem the browser reports."""
    context = browser.new_context(viewport={"width": width, "height": 900})  # type: ignore[attr-defined]
    page = context.new_page()
    problems: list[str] = []
    page.on("pageerror", lambda err: problems.append(f"page error: {err}"))
    page.on(
        "console",
        lambda msg: msg.type == "error" and problems.append(f"console error: {msg.text}"),
    )
    page.on(
        "response",
        lambda r: (
            "/api/" in r.url and r.status >= 400 and problems.append(f"HTTP {r.status} {r.url}")
        ),
    )
    _serve_images(page)
    page.goto(f"{server['base']}/login")
    page.fill("#username", "admin")
    page.fill("#password", PASSWORD)
    page.click("button[type=submit]")
    page.wait_for_url(lambda url: "login" not in url)
    return page, problems


@pytest.mark.parametrize("viewport", list(VIEWPORTS))
@pytest.mark.parametrize(("name", "path", "view"), PAGES, ids=[p[0] for p in PAGES])
def test_the_page_renders(
    browser: object, server: dict[str, str], name: str, path: str, view: str, viewport: str
) -> None:
    page, problems = _signed_in(browser, server, VIEWPORTS[viewport])
    page.goto(server["base"] + path.format(**server))
    page.wait_for_load_state("networkidle")

    # The right page: a failed route falls back to Overview without a word,
    # and load failures surface as toasts rather than console errors.
    shown = page.evaluate(
        "[...document.querySelectorAll('section.view')].filter(v => !v.hidden).map(v => v.id)"
    )
    assert shown == [f"view-{view}"], f"showing {shown}"
    errors = page.locator(".toast.error").all_inner_texts()
    assert not errors, f"error toasts: {errors}"
    assert page.locator("#filterbar").is_visible() == (view == "torrents"), (
        "the torrent filter bar belongs to the torrent table only"
    )
    if viewport == "phone":
        overflow = page.evaluate(
            "document.documentElement.scrollWidth - document.documentElement.clientWidth"
        )
        assert overflow <= 1, f"the page scrolls sideways by {overflow}px"
    assert not problems, "\n".join(problems)
    page.context.close()


def test_filing_and_renaming_through_the_ui(browser: object, server: dict[str, str]) -> None:
    """The handlers only run on interaction: select, file, open, rename."""
    page, problems = _signed_in(browser, server, 1280)
    page.goto(f"{server['base']}/library/unsorted?qbit=docs")
    first = page.locator("#library-root tbody tr").first
    first.locator("input[type=checkbox]").check()
    page.locator("select[aria-label='Subcategory to file into']").select_option(
        label="Documentaries (no qBittorrent name)"
    )
    page.get_by_role("button", name="File 1 selected").click()
    playwright_api.expect(page.locator(".toast.ok").last).to_contain_text("Filed 1 release")

    page.goto(f"{server['base']}/library/video/documentaries")
    page.locator("#library-root tbody a").first.click()
    page.locator(".lib-work .tabs a[data-tab=actions]").click()
    page.wait_for_url("**/actions")
    page.get_by_role("button", name="Rename").click()
    page.locator("#dialog-body input[type=text]").fill("Renamed in the browser")
    page.locator("#dialog-confirm").click()
    playwright_api.expect(page.locator("#library-root h1")).to_contain_text(
        "Renamed in the browser"
    )
    playwright_api.expect(page.locator(".lib-head .badge")).to_have_text("edited")
    # Reloaded from the server, still on the tab it was done from.
    playwright_api.expect(page.locator("[data-work-tab=actions]")).to_be_visible()
    assert not problems, "\n".join(problems)
    page.context.close()


def test_a_cancelled_dialog_leaves_the_next_one_usable(
    browser: object, server: dict[str, str]
) -> None:
    """The dialogs share one confirm button. Merge disables it until a title
    is picked; cancelling that used to leave Move disabled."""
    page, problems = _signed_in(browser, server, 1280)
    page.goto(f"{server['base']}/library/work/{server['work']}/actions")
    page.get_by_role("button", name="Merge another title into this").click()
    playwright_api.expect(page.locator("#dialog-confirm")).to_be_disabled()
    page.locator("#dialog-cancel").click()

    page.locator(".lib-actions-card").get_by_role("button", name="Move").click()
    playwright_api.expect(page.locator("#dialog")).to_be_visible()
    playwright_api.expect(page.locator("#dialog-confirm")).to_be_enabled()
    page.locator("#dialog-cancel").click()
    assert not problems, "\n".join(problems)
    page.context.close()


def test_adding_a_category_in_settings(browser: object, server: dict[str, str]) -> None:
    page, problems = _signed_in(browser, server, 1280)
    page.goto(f"{server['base']}/settings/library")
    page.locator("#category-add").click()
    page.locator("#dialog-body input[type=text]").first.fill("Browser Check")
    page.locator("#dialog-confirm").click()
    playwright_api.expect(page.locator("#category-table")).to_contain_text("Browser Check")
    assert not problems, "\n".join(problems)
    page.context.close()


def test_the_log_stayed_clean(
    server: dict[str, str], tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Nothing the pages did made the server log an error."""
    logs = list(Path(tmp_path_factory.getbasetemp()).glob("browser*/serve.log"))
    assert logs
    text = logs[0].read_text()
    assert "Traceback" not in text and '"error"' not in text, text[-2000:]


SETTINGS_TABS = [
    "instances",
    "trackers",
    "library",
    "tmdb",
    "images",
    "prowlarr",
    "account",
    "audit",
]


@pytest.mark.parametrize("tab", [*SETTINGS_TABS, "nonsense", ""])
def test_a_settings_tab_shows_its_panel_alone(
    browser: object, server: dict[str, str], tab: str
) -> None:
    page, problems = _signed_in(browser, server, 1280)
    page.goto(f"{server['base']}/settings/{tab}".rstrip("/"))
    page.wait_for_load_state("networkidle")
    expected = tab if tab in SETTINGS_TABS else "instances"
    visible = page.evaluate(
        "[...document.querySelectorAll('[data-tab-panel]')].filter(p => !p.hidden)"
        ".map(p => p.dataset.tabPanel)"
    )
    assert visible == [expected], f"showing {visible}"
    current = page.locator("#view-settings .tabs a[aria-current=page]")
    playwright_api.expect(current).to_have_count(1)
    assert current.get_attribute("data-tab") == expected
    assert not problems, "\n".join(problems)
    page.context.close()


def test_clicking_a_tab_is_navigation(browser: object, server: dict[str, str]) -> None:
    """A tab is a link with its own URL: Back returns to the previous tab."""
    page, problems = _signed_in(browser, server, 1280)
    page.goto(f"{server['base']}/settings/instances")
    page.locator(".tabs a[data-tab=prowlarr]").click()
    page.wait_for_url("**/settings/prowlarr")
    playwright_api.expect(page.locator("[data-tab-panel=prowlarr]")).to_be_visible()
    page.go_back()
    page.wait_for_url("**/settings/instances")
    playwright_api.expect(page.locator("[data-tab-panel=instances]")).to_be_visible()
    playwright_api.expect(page.locator("[data-tab-panel=prowlarr]")).to_be_hidden()
    assert not problems, "\n".join(problems)
    page.context.close()


# ── The torrent table ────────────────────────────────────────────────────

_FIRST_VISIBLE = """() => {
  const wrap = document.querySelector('#table-wrap').getBoundingClientRect();
  const head = document.querySelector('#torrent-table thead').getBoundingClientRect();
  const hit = document.elementFromPoint(wrap.left + wrap.width / 2, head.bottom + 10);
  const row = hit && hit.closest('#torrent-body tr');
  return row ? Number(row.getAttribute('aria-rowindex')) : null;
}"""


def test_a_row_stays_pending_until_its_action_shows(
    browser: object, server: dict[str, str]
) -> None:
    """Nearly every delta says only that the seeding time moved. One of those
    showed the row as settled while it still had its old state."""
    page, problems = _signed_in(browser, server, 1280)
    page.goto(f"{server['base']}/torrents")
    page.wait_for_load_state("networkidle")
    pending = page.evaluate(
        """async () => {
          const { store } = await import('/js/store.js');
          const key = store.order[0];
          const [instance, hash] = key.split(':');
          const after = (field, delta) => {
            store.markPending([key], field);
            store.applyDelta({ changed: [{ instance: Number(instance), hash, ...delta }] });
            const pending = Boolean(store.get(key)._pending);
            store.clearPending(key);
            return pending;
          };
          return {
            other: after('state', { seeding_time: 5 }),
            state: after('state', { state: 'stoppedUP' }),
            tags: after('tags', { state: 'uploading' }),
            nothing_shown: after(undefined, { seeding_time: 6 }),
          };
        }"""
    )
    assert pending == {"other": True, "state": False, "tags": True, "nothing_shown": False}
    assert not problems, "\n".join(problems)
    page.context.close()


def test_the_torrent_rows_are_on_screen(browser: object, server: dict[str, str]) -> None:
    """Rows are absolutely positioned after the spacer that gives the table
    its height. Without top: 0 each sat below it — in the DOM, scrolled a
    whole table's height out of sight."""
    page, problems = _signed_in(browser, server, 1280)
    page.goto(f"{server['base']}/torrents")
    page.wait_for_load_state("networkidle")
    assert page.evaluate(_FIRST_VISIBLE) == 1, "the first row is right under the header"

    rows = page.evaluate("document.querySelector('#torrent-body').children.length - 1")
    target = min(rows, 20)
    page.evaluate(
        f"document.querySelector('#table-wrap').scrollTop = {target} * "
        "parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--row-height'))"
    )
    page.wait_for_timeout(200)
    assert page.evaluate(_FIRST_VISIBLE) == target + 1, "scrolled rows line up with the scroll"
    assert not problems, "\n".join(problems)
    page.context.close()


# ── A title's page ───────────────────────────────────────────────────────


def _serve_images(page: object) -> None:
    """The descriptions' image host, answered here: a picture and a banner."""
    sizes = {"thumb.png": (320, 200), "full.png": (640, 400), "banner.png": (600, 40)}

    def fulfil(route: object) -> None:
        name = route.request.url.rsplit("/", 1)[-1]  # type: ignore[attr-defined]
        route.fulfill(  # type: ignore[attr-defined]
            status=200, content_type="image/png", body=_png(*sizes.get(name, (1, 1)))
        )

    page.route(re.compile(r"^https://[^/]*\.example/"), fulfil)  # type: ignore[attr-defined]


def test_a_title_opens_on_its_calewood_description(browser: object, server: dict[str, str]) -> None:
    page, problems = _signed_in(browser, server, 1280)
    page.goto(f"{server['base']}/library/work/{server['work']}")
    playwright_api.expect(page.locator(".lib-work .tabs a[aria-current=page]")).to_have_attribute(
        "data-tab", "description"
    )
    text = page.locator("[data-work-tab=description] .bbcode")
    playwright_api.expect(text.locator("strong")).to_have_text("Calewood description")
    playwright_api.expect(text.locator(".bb-table td").first).to_have_text("Coloured")

    # Nothing it holds runs, and nothing but http(s) becomes a link or image.
    assert page.evaluate("document.querySelectorAll('.bbcode script').length") == 0
    playwright_api.expect(text).to_contain_text("<script>alert(2)</script> [BDX][FR]")
    hrefs = text.locator("a").evaluate_all("as => as.map(a => a.href)")
    srcs = text.locator("img").evaluate_all("is => is.map(i => i.src)")
    assert all(h.startswith("https://") for h in hrefs), hrefs
    assert all(s.startswith("https://") for s in srcs), srcs

    page.locator("select[aria-label='Description shown']").select_option(
        label="Sharewood description"
    )
    playwright_api.expect(text.locator("em")).to_have_text("The Sharewood description")

    page.get_by_role("button", name="View NFO").click()
    playwright_api.expect(page.locator("#dialog-body pre")).to_have_text("╔══ THE NFO ══╗")
    page.locator("#dialog-confirm").click()
    assert not problems, "\n".join(problems)
    page.context.close()


def test_images_wait_for_their_site_to_be_allowed(browser: object, server: dict[str, str]) -> None:
    """An image from a site not decided yet is never requested: a notice
    offers to allow or block the site. Allowing shows it; blocking hides it
    and the notice stops asking."""
    page, problems = _signed_in(browser, server, 1280)
    asked: list[str] = []
    page.on(
        "request",
        lambda r: (
            re.match(r"https://(pics\.held|cdn\.spam)\.example/", r.url) and asked.append(r.url)
        ),
    )
    page.goto(f"{server['base']}/library/work/{server['work']}")
    panel = page.locator("[data-work-tab=description]")
    notice = panel.locator(".img-notice")
    playwright_api.expect(notice.locator("li")).to_have_count(2)
    playwright_api.expect(panel.locator(".bb-img-held")).to_have_count(2)
    assert asked == [], "nothing is loaded from an undecided site"

    notice.locator("li", has_text="pics.held.example").get_by_role("button", name="Allow").click()
    playwright_api.expect(
        panel.locator("img[src='https://pics.held.example/held.png']")
    ).to_have_count(1)
    playwright_api.expect(notice.locator("li")).to_have_count(1)

    notice.locator("li", has_text="cdn.spam.example").get_by_role("button", name="Block").click()
    playwright_api.expect(panel.locator(".img-notice")).to_have_count(0)
    playwright_api.expect(panel.locator(".bb-img-held")).to_have_count(0)

    page.reload()
    playwright_api.expect(
        page.locator("[data-work-tab=description] .bbcode strong")
    ).to_be_visible()
    playwright_api.expect(page.locator(".img-notice")).to_have_count(0)
    assert not any("spam" in url for url in asked), "a blocked site is never asked"

    # Both decisions are listed in Settings, and can be undone there.
    page.goto(f"{server['base']}/settings/images")
    table = page.locator("#image-domain-table")
    playwright_api.expect(table.locator("tr[data-domain='held.example'] select")).to_have_value(
        "allowed"
    )
    playwright_api.expect(table.locator("tr[data-domain='spam.example'] select")).to_have_value(
        "blocked"
    )
    for domain in ("held.example", "spam.example"):
        page.get_by_role("button", name=f"Forget {domain}").click()
        playwright_api.expect(table.locator(f"tr[data-domain='{domain}']")).to_have_count(0)
    assert not problems, "\n".join(problems)
    page.context.close()


def test_screenshots_leave_out_banners(browser: object, server: dict[str, str]) -> None:
    page, problems = _signed_in(browser, server, 1280)
    page.goto(f"{server['base']}/library/work/{server['work']}/screenshots")
    panel = page.locator("[data-work-tab=screenshots]")
    playwright_api.expect(panel).to_contain_text("1 image")
    shots = panel.locator(".lib-shot a")
    playwright_api.expect(shots).to_have_count(1)
    assert shots.get_attribute("href") == "https://img.example/full.png", (
        "a thumbnail links to the full size it was wrapped in"
    )
    assert not problems, "\n".join(problems)
    page.context.close()


def test_switching_tabs_is_navigation_without_a_refetch(
    browser: object, server: dict[str, str]
) -> None:
    page, problems = _signed_in(browser, server, 1280)
    page.goto(f"{server['base']}/library/work/{server['work']}")
    page.wait_for_load_state("networkidle")
    fetched: list[str] = []
    page.on("request", lambda r: "/api/v1/library/" in r.url and fetched.append(r.url))

    page.locator(".lib-work .tabs a[data-tab=releases]").click()
    page.wait_for_url(f"**/library/work/{server['work']}/releases")
    playwright_api.expect(page.locator("[data-work-tab=releases]")).to_be_visible()
    playwright_api.expect(page.locator("[data-work-tab=description]")).to_be_hidden()
    page.locator(".lib-work .tabs a[data-tab=trackers]").click()
    playwright_api.expect(page.locator("[data-work-tab=trackers] table")).to_be_visible()

    page.go_back()
    page.wait_for_url(f"**/library/work/{server['work']}/releases")
    page.go_back()
    page.wait_for_url(f"**/library/work/{server['work']}")
    playwright_api.expect(page.locator("[data-work-tab=description]")).to_be_visible()
    assert fetched == [], f"a tab switch fetched {fetched}"
    assert not problems, "\n".join(problems)
    page.context.close()


# ── Trackers ─────────────────────────────────────────────────────────────


def test_the_trackers_page_only_reports(browser: object, server: dict[str, str]) -> None:
    """Stats only; each name leads to the tracker's page in Settings."""
    page, problems = _signed_in(browser, server, 1280)
    page.goto(f"{server['base']}/trackers")
    table = page.locator("#tracker-table")
    playwright_api.expect(table.locator("tbody tr").first).to_be_visible()
    buttons = table.locator("tbody button").all_inner_texts()
    assert set(buttons) <= {"▸", "▾"}, f"edit controls on the stats page: {buttons}"

    table.locator("tbody a").first.click()
    page.wait_for_url("**/settings/trackers/*")
    playwright_api.expect(page.locator("#tracker-settings-page h1")).to_be_visible()
    playwright_api.expect(page.locator("#tracker-settings-list")).to_be_hidden()
    playwright_api.expect(
        page.locator("nav[aria-label='Settings sections'] a[aria-current=page]")
    ).to_have_attribute("data-tab", "trackers")
    assert not problems, "\n".join(problems)
    page.context.close()


def test_the_trackers_page_shows_site_volumes(browser: object, server: dict[str, str]) -> None:
    """No Policy column and no Prowlarr badge; the site's download and
    upload volumes between Site ratio and Buffer, a dash where there are
    none."""
    page, problems = _signed_in(browser, server, 1280)
    page.goto(f"{server['base']}/trackers")
    table = page.locator("#tracker-table")
    headers = [h.strip() for h in table.locator("thead th").all_inner_texts()]
    assert "Policy" not in headers
    at = headers.index("Site ratio")
    assert headers[at : at + 4] == ["Site ratio", "Site downloaded", "Site uploaded", "Buffer"]
    playwright_api.expect(table.locator("tbody tr").first).to_be_visible()
    assert table.locator("tbody .badge", has_text="prowlarr").count() == 0

    def row(slug: str) -> object:
        return table.locator("tbody tr", has=page.locator(f"a[href$='/trackers/{slug}']"))

    read = row(server["read_tracker"])
    playwright_api.expect(read.locator("td.site-downloaded")).to_have_text("10 GiB")
    playwright_api.expect(read.locator("td.site-uploaded")).to_have_text("14 GiB")
    playwright_api.expect(row(server["tracker"]).locator("td.site-uploaded")).to_have_text("—")
    assert not problems, "\n".join(problems)
    page.context.close()


def _answers(server: dict[str, str], slug: str) -> dict[str, str]:
    with httpx.Client(base_url=server["base"]) as client:
        client.post("/api/v1/auth/login", json={"username": "admin", "password": PASSWORD})
        items = client.get(f"/api/v1/trackers/{slug}/subcategories").json()["items"]
    return {s["path"]: s["state"] for s in items}


def test_a_tracker_answers_per_subcategory(browser: object, server: dict[str, str]) -> None:
    """One row's choice saves at once; a group's "All" sets each of its
    subcategories; the work page then counts the tracker."""
    slug = server["tracker"]
    page, problems = _signed_in(browser, server, 1280)
    page.goto(f"{server['base']}/settings/trackers/{slug}/library")
    card = page.locator("#tracker-subcategories")
    movies = card.locator(".ts-row[data-path='video/movies']")

    with page.expect_response(
        lambda r: r.url.endswith("/subcategories") and r.request.method == "PUT"
    ):
        movies.locator("label[data-value=allowed]").click()
    assert _answers(server, slug)["video/movies"] == "allowed"
    playwright_api.expect(movies.locator("input[value=allowed]")).to_be_checked()

    audio = card.locator(".ts-group").filter(has=page.locator("h3", has_text="Audios"))
    with page.expect_response(
        lambda r: r.url.endswith("/subcategories") and r.request.method == "PUT"
    ):
        audio.get_by_role("button", name="Ignored").click()
    answers = _answers(server, slug)
    assert {v for p, v in answers.items() if p.startswith("audios/")} == {"ignored"}
    playwright_api.expect(card).to_contain_text("ignored")

    page.goto(f"{server['base']}/library/work/{server['work']}/trackers")
    row = page.locator("#library-root tr", has=page.locator(f"a[href$='/trackers/{slug}/library']"))
    state = row.get_attribute("data-state")
    assert state in {"present", "missing"}, f"an allowed tracker is counted, got {state}"
    assert not problems, "\n".join(problems)
    page.context.close()


def test_a_site_account_is_saved_without_showing_its_secret(
    browser: object, server: dict[str, str]
) -> None:
    """The engine decides the ways in; the secret goes in and never comes
    back; a refresh that cannot reach the site says so on the page."""
    slug = server["tracker"]
    page, problems = _signed_in(browser, server, 1280)
    page.goto(f"{server['base']}/settings/trackers/{slug}/account")
    card = page.locator("#site-account")
    playwright_api.expect(card).to_contain_text("Not set")

    card.locator("select[aria-label='Site engine']").select_option("gazelle")
    auths = card.locator("select[aria-label='How tm logs in'] option")
    assert auths.evaluate_all("os => os.map(o => o.value)") == ["api_key", "password"]
    card.locator("select[aria-label='Site engine']").select_option("xbtit")
    assert auths.evaluate_all("os => os.map(o => o.value)") == ["password", "cookie"]
    playwright_api.expect(card).to_contain_text("security code")
    card.locator("select[aria-label='Site engine']").select_option("unit3d")
    assert auths.evaluate_all("os => os.map(o => o.value)") == ["password", "cookie"]

    card.locator("select[aria-label='How tm logs in']").select_option("cookie")
    playwright_api.expect(card.get_by_label("Username")).to_be_hidden()
    card.get_by_label("Site", exact=True).fill("http://127.0.0.1:1")
    card.get_by_label("Cookie").fill("laravel_session=very-secret-cookie")
    card.get_by_role("button", name="Save").click()
    playwright_api.expect(page.locator(".toast.ok").last).to_contain_text("Account saved")
    playwright_api.expect(card.get_by_label("Cookie")).to_have_attribute(
        "placeholder", "stored — leave blank to keep"
    )
    assert "very-secret-cookie" not in page.content()

    card.get_by_role("button", name="Refresh now").click()
    playwright_api.expect(page.locator("#site-account .error-text")).to_contain_text(
        "Last attempt failed: cannot reach"
    )
    # The refresh's own 502 is the point of this test, not a problem.
    unexpected = [p for p in problems if "account/refresh" not in p and "status of 502" not in p]
    assert not unexpected, "\n".join(unexpected)

    page.get_by_role("button", name="Forget the account").click()
    playwright_api.expect(page.locator("#site-account")).to_contain_text("Not set")
    page.context.close()


def test_the_browser_identity_copies_this_browser(browser: object, server: dict[str, str]) -> None:
    page, problems = _signed_in(browser, server, 1280)
    page.goto(f"{server['base']}/settings/trackers")
    root = page.locator("#site-identity")
    ua = root.get_by_label("User-Agent", exact=True)
    playwright_api.expect(ua).to_have_attribute("placeholder", re.compile(r"^torrent-manager/"))
    root.get_by_role("button", name="Use this browser's").first.click()
    root.get_by_role("button", name="Use this browser's").last.click()
    mine = page.evaluate("navigator.userAgent")
    playwright_api.expect(ua).to_have_value(mine)
    extra = root.get_by_label("Extra headers")
    extra.fill("Cookie: a=b")
    root.get_by_role("button", name="Save").click()
    playwright_api.expect(page.locator(".toast.error").last).to_contain_text("set by tm itself")
    extra.fill("DNT: 1\n\nSec-GPC: 1")
    root.get_by_role("button", name="Save").click()
    playwright_api.expect(page.locator(".toast.ok").last).to_contain_text("Browser identity saved")
    sent = root.get_by_label("Headers sent")
    playwright_api.expect(sent).to_contain_text(f"User-Agent: {mine}")
    playwright_api.expect(sent).to_contain_text(re.compile(r"DNT: 1\nSec-GPC: 1$"))
    playwright_api.expect(extra).to_have_value("DNT: 1\nSec-GPC: 1")
    with httpx.Client(base_url=server["base"]) as client:
        client.post("/api/v1/auth/login", json={"username": "admin", "password": PASSWORD})
        saved = client.get("/api/v1/site-identity").json()
        assert saved["user_agent"] == mine and saved["accept_language"]
        assert saved["extra_headers"] == "DNT: 1\nSec-GPC: 1"
        client.headers["X-CSRF-Token"] = client.cookies["tm_csrf"]
        client.put("/api/v1/site-identity", json={})
    unexpected = [p for p in problems if "site-identity" not in p and "status of 422" not in p]
    assert not unexpected, "\n".join(unexpected)
    page.context.close()


def test_ratio_history_on_the_homepage_and_the_tracker_page(
    browser: object, server: dict[str, str]
) -> None:
    slug = server["read_tracker"]
    page, problems = _signed_in(browser, server, 1280)
    page.goto(f"{server['base']}/overview")
    card = page.locator("#ratio-history")
    line = card.locator(f"svg g[data-series='{slug}'] path.multi-line")
    playwright_api.expect(line).to_have_count(1)
    key = card.locator(f".ratio-key[data-series='{slug}']")
    playwright_api.expect(key).to_contain_text("1.40")
    playwright_api.expect(key).to_have_attribute("aria-pressed", "true")
    assert card.locator("svg").get_attribute("aria-label").startswith("Ratio of 1 trackers")
    assert card.locator(".ratio-key").count() == 1, "only trackers with readings"

    page.goto(f"{server['base']}/settings/trackers/{slug}/account")
    history = page.locator("#site-account .site-history")
    playwright_api.expect(history.locator("svg path.line")).to_have_count(1)
    playwright_api.expect(history.locator(".reference text")).to_have_text("required 0.6")
    history.locator("details.table-view summary").first.click()
    playwright_api.expect(history.locator("details.table-view tbody tr")).to_have_count(6)
    assert not problems, "\n".join(problems)
    page.context.close()


def test_a_trackers_page_is_in_tabs(browser: object, server: dict[str, str]) -> None:
    """One URL per tab; switching fetches nothing and Back steps through
    them; a save reloads the page on the tab it was made from."""
    slug = server["tracker"]
    page, problems = _signed_in(browser, server, 1280)
    page.goto(f"{server['base']}/settings/trackers/{slug}")
    shown = "() => [...document.querySelectorAll('[data-page-panel]')].filter(p => !p.hidden).map(p => p.dataset.pagePanel)"
    playwright_api.expect(page.locator("[data-page-tab][aria-current=page]")).to_have_attribute(
        "data-page-tab", "tracker"
    )
    assert page.evaluate(shown) == ["tracker"]

    fetched: list[str] = []
    page.on("request", lambda r: f"/api/v1/trackers/{slug}" in r.url and fetched.append(r.url))
    for tab in ("account", "policy", "library", "upload"):
        page.locator(f"[data-page-tab={tab}]").click()
        page.wait_for_url(f"**/settings/trackers/{slug}/{tab}")
        assert page.evaluate(shown) == [tab]
    assert fetched == [], f"a tab switch fetched {fetched}"
    assert page.title().startswith("Upload · ")
    page.go_back()
    page.wait_for_url(f"**/settings/trackers/{slug}/library")
    assert page.evaluate(shown) == ["library"]

    page.goto(f"{server['base']}/settings/trackers/{slug}/policy")
    page.get_by_role("button", name="Save policy").click()
    playwright_api.expect(page.locator(".toast.ok").last).to_contain_text("Policy saved")
    assert page.evaluate(shown) == ["policy"], "still on the tab it was saved from"

    # An unknown tab is the first one, not an empty page.
    page.goto(f"{server['base']}/settings/trackers/{slug}/nonsense")
    playwright_api.expect(page.locator("[data-page-panel=tracker]")).to_be_visible()

    # A title's tracker links to what the tracker takes.
    page.goto(f"{server['base']}/library/work/{server['work']}/trackers")
    page.locator(f"#library-root a[href$='/trackers/{slug}/library']").click()
    page.wait_for_url(f"**/settings/trackers/{slug}/library")
    playwright_api.expect(page.locator("#tracker-subcategories")).to_be_visible()
    assert not problems, "\n".join(problems)
    page.context.close()


def test_every_trackers_ratio_on_one_log_chart(browser: object, server: dict[str, str]) -> None:
    """Seven trackers on one log scale: five coloured — at first the lowest
    ratios — the rest grey; the legend colours another, releasing the first
    picked; a ratio under the site's requirement is said in text."""
    import time as clock

    now = int(clock.time())
    ratios = {"a": 0.4, "b": 0.8, "c": 1.2, "d": 3.0, "e": 9.0, "f": 40.0, "g": 150.0}
    items = [
        {
            "slug": slug,
            "name": f"Tracker {slug.upper()}",
            "readings": [
                {
                    "at": now - (3 - i) * 86400,
                    "ratio": ratio * (0.9 + i * 0.05),
                    "required_ratio": 0.6 if slug == "a" else None,
                }
                for i in range(3)
            ]
            + ([{"at": now - 4 * 86400, "ratio": 0}] if slug == "g" else []),
        }
        for slug, ratio in ratios.items()
    ]
    for item in items:
        item["readings"].sort(key=lambda r: r["at"])
    page, problems = _signed_in(browser, server, 1280)
    page.route("**/api/v1/site-stats*", lambda route: route.fulfill(json={"items": items}))
    page.goto(f"{server['base']}/overview")
    card = page.locator("#ratio-history")
    playwright_api.expect(card.locator("svg g.series")).to_have_count(7)

    def coloured() -> list[str]:
        return card.locator(".ratio-key[aria-pressed=true]").evaluate_all(
            "ks => ks.map(k => k.dataset.series)"
        )

    assert sorted(coloured()) == ["a", "b", "c", "d", "e"], "the five lowest ratios"
    assert card.locator("svg g.series.strong").count() == 5
    grey = card.locator("svg g[data-series='g'] path").get_attribute("style")
    assert "viz-deemph" in grey

    card.locator(".ratio-key[data-series='g']").click()
    assert "g" in coloured() and len(coloured()) == 5
    assert "viz-deemph" not in card.locator("svg g[data-series='g'] path").get_attribute("style")

    playwright_api.expect(card.locator(".ratio-key[data-series='a'] .needs")).to_have_text(
        "▲ needs 0.6"
    )
    playwright_api.expect(card).to_contain_text("left out for Tracker G")
    assert "null" not in card.inner_text()
    card.locator("svg").scroll_into_view_if_needed()
    box = card.locator("svg").bounding_box()
    page.mouse.move(box["x"] + box["width"] * 0.7, box["y"] + box["height"] / 2)
    tooltip = card.locator(".chart-tooltip")
    playwright_api.expect(tooltip).to_be_visible()
    playwright_api.expect(tooltip.locator(".row")).to_have_count(7)
    # From the legend straight onto the chart: the highlight must not
    # swallow the hover.
    card.locator(".ratio-key[data-series='b']").hover()
    playwright_api.expect(card.locator("svg g[data-series='b']")).to_have_class(
        re.compile("hovered")
    )
    page.mouse.move(box["x"] + box["width"] * 0.5, box["y"] + box["height"] / 2)
    playwright_api.expect(tooltip).to_be_visible()
    ticks = card.locator("svg text.tick").evaluate_all("ts => ts.map(t => t.textContent)")
    assert "1" in ticks and "100" in ticks, f"a log axis: {ticks}"
    assert not problems, "\n".join(problems)
    page.context.close()


def test_the_ratio_chart_has_one_point_a_day(browser: object, server: dict[str, str]) -> None:
    """Readings of the same day are one point, the day's last; every
    tracker's points line up on the same days, and the tooltip gives one."""
    from datetime import datetime, timedelta

    morning = datetime.now().replace(hour=8, minute=0, second=0, microsecond=0)

    def at(days_ago: int, hours: int = 0) -> int:
        return int((morning - timedelta(days=days_ago, hours=-hours)).timestamp())

    items = [
        {
            "slug": "a",
            "name": "Tracker A",
            "readings": [
                {"at": at(3), "ratio": 1.0},
                {"at": at(2), "ratio": 1.1},
                {"at": at(2, 6), "ratio": 1.2},
                {"at": at(2, 12), "ratio": 1.3},
                {"at": at(1), "ratio": 1.4},
                {"at": at(1, 2), "ratio": None},
            ],
        },
        {
            "slug": "b",
            "name": "Tracker B",
            "readings": [{"at": at(2, 3), "ratio": 5.0}, {"at": at(1, 9), "ratio": 6.0}],
        },
    ]
    page, problems = _signed_in(browser, server, 1280)
    page.route("**/api/v1/site-stats*", lambda route: route.fulfill(json={"items": items}))
    page.goto(f"{server['base']}/overview")
    card = page.locator("#ratio-history")
    dots = card.locator("svg g[data-series='a'] circle")
    playwright_api.expect(dots).to_have_count(3)
    a_days = dots.evaluate_all("ds => ds.map(d => d.dataset.t)")
    b_days = card.locator("svg g[data-series='b'] circle").evaluate_all(
        "ds => ds.map(d => d.dataset.t)"
    )
    assert b_days == a_days[1:], "the same days, at the same place"
    playwright_api.expect(card.locator(".ratio-key[data-series='a'] b")).to_have_text("1.40")

    card.locator("svg").scroll_into_view_if_needed()
    box = card.locator("svg").bounding_box()
    page.mouse.move(box["x"] + box["width"] * 0.55, box["y"] + box["height"] / 2)
    tooltip = card.locator(".chart-tooltip")
    playwright_api.expect(tooltip.locator(".row")).to_have_count(2)
    playwright_api.expect(tooltip).to_contain_text("1.30"), "the day's last reading"
    playwright_api.expect(tooltip.locator(".when")).not_to_contain_text(":")
    playwright_api.expect(card.locator("svg circle.at")).to_have_count(2)
    assert not problems, "\n".join(problems)
    page.context.close()


def test_the_download_tab(browser: object, server: dict[str, str]) -> None:
    """No account, an engine that cannot download, and the UNIT3D flow:
    look up, choose instance and category, add. tm's own lookup and add
    calls are answered here — they reach a real site otherwise."""
    page, problems = _signed_in(browser, server, 1280)
    page.goto(f"{server['base']}/settings/trackers/{server['tracker']}/download")
    playwright_api.expect(page.locator("#site-download")).to_contain_text(
        "set it up in Site account"
    )
    page.goto(f"{server['base']}/settings/trackers/{server['read_tracker']}/download")
    playwright_api.expect(page.locator("#site-download")).to_contain_text("not supported yet")

    slug = server["unit3d_tracker"]
    sent: list[dict] = []

    def lookup(route: object) -> None:
        body = json.loads(route.request.post_data)  # type: ignore[attr-defined]
        assert body == {"torrent": "https://unit3d.example/torrents/123"}
        route.fulfill(  # type: ignore[attr-defined]
            json={
                "token": "tok-1",
                "torrent_id": 123,
                "infohash": "ab" * 20,
                "name": "Some.Movie.2024.1080p",
                "size": 8 * 1024**3,
                "files": 3,
                "private": True,
                "held": [{"instance": 2, "name": "elsewhere"}],
            }
        )

    def add(route: object) -> None:
        sent.append(json.loads(route.request.post_data))  # type: ignore[attr-defined]
        route.fulfill(  # type: ignore[attr-defined]
            json={
                "added": [{"hash": "ab" * 20, "name": "Some.Movie.2024.1080p"}],
                "duplicates": [],
                "failed": [],
            }
        )

    page.route(f"**/api/v1/trackers/{slug}/download/lookup", lookup)
    page.route(f"**/api/v1/trackers/{slug}/download", add)
    page.route(
        "**/api/v1/instances/*/preferences",
        lambda route: route.fulfill(
            json={
                "save_path": "/data",
                "categories": {"films": "/data/films", "tv": ""},
                "tags": [],
                "allowed_paths": [],
            }
        ),
    )
    page.goto(f"{server['base']}/settings/trackers/{slug}/download")
    card = page.locator("#site-download")
    card.get_by_label("Torrent id or address").fill("https://unit3d.example/torrents/123")
    card.get_by_role("button", name="Look up").click()
    preview = card.locator(".download-preview")
    playwright_api.expect(preview.locator("h3")).to_have_text("Some.Movie.2024.1080p")
    playwright_api.expect(preview).to_contain_text("8.0 GiB · 3 files · #123")
    playwright_api.expect(preview).to_contain_text("Already on elsewhere")
    playwright_api.expect(preview.get_by_label("Category").locator("option")).to_have_count(3)
    preview.get_by_label("Category").select_option("films")
    preview.get_by_label("Tags").fill("new, fr")
    preview.get_by_role("button", name="Add").click()
    playwright_api.expect(page.locator(".toast.ok").last).to_contain_text("Added to")
    assert sent and sent[0]["token"] == "tok-1" and sent[0]["category"] == "films"
    assert sent[0]["tags"] == ["new", "fr"] and sent[0]["paused"] is False
    playwright_api.expect(card.locator(".download-preview")).to_have_count(0)

    # The instance and category are remembered for this tracker.
    card.get_by_label("Torrent id or address").fill("https://unit3d.example/torrents/123")
    card.get_by_role("button", name="Look up").click()
    playwright_api.expect(card.get_by_label("Category")).to_have_value("films")
    assert not problems, "\n".join(problems)
    page.context.close()


def test_the_tracker_list_shows_each_engine(browser: object, server: dict[str, str]) -> None:
    """The engine of each tracker's site account, where there is one, in
    place of the announce hosts."""
    page, problems = _signed_in(browser, server, 1280)
    page.goto(f"{server['base']}/settings/trackers")
    table = page.locator("#tracker-settings-table")
    playwright_api.expect(table.locator("thead")).to_contain_text("Engine")
    playwright_api.expect(table.locator("thead")).not_to_contain_text("Announce hosts")

    def engine(slug: str) -> object:
        return table.locator("tbody tr", has=page.locator(f"a[href$='/trackers/{slug}']")).locator(
            "td.engine"
        )

    # The name alone: no slug under it, no Prowlarr badge beside it.
    first = table.locator("tbody tr td:first-child")
    names = first.all_inner_texts()
    assert names and all("\n" not in n.strip() for n in names), names
    assert table.locator("tbody .badge", has_text="prowlarr").count() == 0
    assert not any(server["tracker"] == n.strip() for n in names), "the slug is not shown"
    playwright_api.expect(engine(server["unit3d_tracker"])).to_have_text("UNIT3D")
    playwright_api.expect(engine(server["read_tracker"])).to_have_text("Gazelle")
    playwright_api.expect(engine(server["tracker"])).to_have_text("—")
    engine(server["unit3d_tracker"]).locator("a").click()
    page.wait_for_url(f"**/settings/trackers/{server['unit3d_tracker']}/account")
    assert not problems, "\n".join(problems)
    page.context.close()


def test_flaresolverr_is_set_then_chosen_per_tracker(
    browser: object, server: dict[str, str]
) -> None:
    slug = server["read_tracker"]
    page, problems = _signed_in(browser, server, 1280)
    page.goto(f"{server['base']}/settings/trackers/{slug}/account")
    via = page.locator("#site-account").get_by_label("Go through FlareSolverr", exact=False)
    playwright_api.expect(via).to_be_disabled()
    playwright_api.expect(page.locator("#site-account")).to_contain_text(
        "Set FlareSolverr's address"
    )

    # Its Test answers here: no FlareSolverr runs beside the test server.
    page.route(
        "**/api/v1/flaresolverr/test",
        lambda route: route.fulfill(json={"url": "http://flaresolverr:8191", "version": "3.3.21"}),
    )
    page.goto(f"{server['base']}/settings/trackers")
    card = page.locator("#flaresolverr")
    card.get_by_label("FlareSolverr address").fill("http://flaresolverr:8191")
    card.get_by_role("button", name="Save").click()
    playwright_api.expect(page.locator(".toast.ok").last).to_contain_text("FlareSolverr saved")
    playwright_api.expect(card).to_contain_text("FlareSolverr 3.3.21 answers")

    page.goto(f"{server['base']}/settings/trackers/{slug}/account")
    via = page.locator("#site-account").get_by_label("Go through FlareSolverr", exact=False)
    playwright_api.expect(via).to_be_enabled()
    via.check()
    page.locator("#site-account").get_by_label("API key").fill("a-key")
    page.locator("#site-account").get_by_role("button", name="Save").click()
    playwright_api.expect(page.locator(".toast.ok").last).to_contain_text("Account saved")
    with httpx.Client(base_url=server["base"]) as client:
        client.post("/api/v1/auth/login", json={"username": "admin", "password": PASSWORD})
        assert client.get(f"/api/v1/trackers/{slug}").json()["account"]["via_flaresolverr"]
        client.headers["X-CSRF-Token"] = client.cookies["tm_csrf"]
        # Put back as the fixture made them: other tests read this tracker.
        client.put(
            f"/api/v1/trackers/{slug}/account",
            json={
                "engine": "gazelle",
                "base_url": "https://site.example",
                "auth": "api_key",
                "enabled": False,
            },
        ).raise_for_status()
        client.put("/api/v1/flaresolverr", json={"url": ""}).raise_for_status()
    assert not problems, "\n".join(problems)
    page.context.close()


LOGIN_PAGE = {
    "url": "https://odd.example/login.php",
    "final_url": "https://odd.example/login.php",
    "status": 200,
    "title": "Login",
    "logged_in": False,
    "captcha": False,
    "forms": [
        {
            "index": 0,
            "action": "browse.php",
            "fields": [{"name": "search", "kind": "text", "value": ""}],
            "passwords": [],
            "texts": ["search"],
        },
        {
            "index": 1,
            "action": "takelogin.php",
            "fields": [
                {"name": "returnto", "kind": "other", "value": "/index.php"},
                {"name": "nick", "kind": "text", "value": ""},
                {"name": "pass_word", "kind": "password", "value": ""},
            ],
            "passwords": ["pass_word"],
            "texts": ["nick"],
        },
    ],
    "candidates": [],
    "text": "Login",
    "raw": "<form></form>",
}
HOME_PAGE = {
    **LOGIN_PAGE,
    "url": "https://odd.example/index.php",
    "final_url": "https://odd.example/index.php",
    "title": "Home",
    "logged_in": True,
    "forms": [],
    "text": "Logout | me",
    "raw": '<a href="logout.php">Logout</a> <a href="userdetails.php?id=7">me</a>',
}
PROFILE_PAGE = {
    **HOME_PAGE,
    "url": "https://odd.example/userdetails.php?id=7",
    "final_url": "https://odd.example/userdetails.php?id=7",
    "title": "me",
    "candidates": [
        {"label": "Uploaded", "value": "1.21 TB", "kind": "size", "guess": "uploaded"},
        {"label": "Share ratio", "value": "3.103", "kind": "ratio", "guess": "ratio"},
    ],
    "text": "Uploaded | 1.21 TB | Share ratio | 3.103",
}


def test_a_recipe_is_built_in_the_workbench(browser: object, server: dict[str, str]) -> None:
    """Custom engine: load the login page, its form and fields picked;
    try the login; load pages, capture the id, use two pairs as figures;
    test; save — and the recipe is what the server keeps. The workbench's
    calls, which reach a real site otherwise, are answered here."""
    slug = server["tracker"]
    seen: dict[str, list] = {"page": [], "login": [], "explain": []}

    def answer(kind: str, reply):
        def handle(route: object) -> None:
            body = json.loads(route.request.post_data)  # type: ignore[attr-defined]
            seen[kind].append(body)
            route.fulfill(json=reply(body))  # type: ignore[attr-defined]

        return handle

    pages = {
        "/login.php": LOGIN_PAGE,
        "/index.php": HOME_PAGE,
        "/userdetails.php?id=7": PROFILE_PAGE,
    }
    page, problems = _signed_in(browser, server, 1280)
    page.route(f"**/trackers/{slug}/workbench/page", answer("page", lambda b: pages[b["url"]]))
    page.route(
        f"**/trackers/{slug}/workbench/login",
        answer("login", lambda b: {"logged_in": True, "cookies": ["pass"]}),
    )
    page.route(
        f"**/trackers/{slug}/workbench/explain",
        answer(
            "explain",
            lambda b: {
                "login": "logged in",
                "steps": [
                    {
                        "url": "/index.php",
                        "status": 200,
                        "final_url": "",
                        "logged_in": True,
                        "captures": {"user_id": "7"},
                        "error": "",
                    },
                    {
                        "url": "/userdetails.php?id=7",
                        "status": 200,
                        "final_url": "",
                        "logged_in": True,
                        "captures": {},
                        "error": "",
                    },
                ],
                "fields": [
                    {
                        "figure": "uploaded",
                        "matched": "1.21 TB",
                        "value": 1330389446410,
                        "error": "",
                    },
                    {"figure": "ratio", "matched": "3.103", "value": 3.103, "error": ""},
                ],
                "stats": {"ratio": 3.103},
                "error": "",
            },
        ),
    )
    page.goto(f"{server['base']}/settings/trackers/{slug}/account")
    card = page.locator("#site-account")
    card.locator("select[aria-label='Site engine']").select_option("custom")
    card.get_by_label("Site", exact=True).fill("https://odd.example")
    card.get_by_label("Username").fill("me")
    card.get_by_label("Password").fill("pw")
    bench = card.locator("#workbench")
    playwright_api.expect(bench).to_be_visible()

    bench.get_by_label("Login page").fill("/login.php")
    bench.locator("button", has_text="Load").first.click()
    playwright_api.expect(bench.get_by_label("Login form")).to_have_value("1")
    playwright_api.expect(bench.get_by_label("Username field")).to_have_value("nick")
    playwright_api.expect(bench.get_by_label("Password field")).to_have_value("pass_word")
    bench.get_by_role("button", name="Try login").click()
    playwright_api.expect(bench).to_contain_text("✓ logged in — cookies pass")
    assert seen["login"][-1]["login"] == {
        "url": "/login.php",
        "form": 1,
        "username_field": "nick",
        "password_field": "pass_word",
    }
    assert seen["login"][-1]["secret"] == "pw"

    first = bench.locator(".wb-step[data-step='0']")
    first.get_by_label("Page 1 address").fill("/index.php")
    first.get_by_role("button", name="Load").click()
    playwright_api.expect(first).to_contain_text("logged in")
    first.get_by_label("Capture name").fill("user_id")
    first.get_by_label("Capture regex").fill(r"userdetails\.php\?id=(\d+)")
    first.get_by_role("button", name="Add capture").click()
    playwright_api.expect(
        bench.locator(".wb-step[data-step='0'] [data-capture='user_id']")
    ).to_contain_text("= 7")

    bench.get_by_role("button", name="Add a page").click()
    second = bench.locator(".wb-step[data-step='1']")
    playwright_api.expect(second).to_contain_text("{user_id}")
    second.get_by_label("Page 2 address").fill("/userdetails.php?id={user_id}")
    second.get_by_role("button", name="Load").click()
    assert_url = lambda: seen["page"][-1]["url"]  # noqa: E731
    playwright_api.expect(second.locator("tr[data-label='Share ratio']")).to_be_visible()
    assert assert_url() == "/userdetails.php?id=7", "the capture filled in the address"
    second.locator("tr[data-label='Uploaded'] select").select_option("uploaded")
    second.locator("tr[data-label='Share ratio'] select").select_option("ratio")
    playwright_api.expect(bench.get_by_label("Ratio pattern", exact=True)).to_have_value(
        "Share ratio"
    )

    bench.get_by_role("button", name="Test the recipe").click()
    playwright_api.expect(bench.locator("tr[data-figure='ratio']")).to_contain_text("3.103")
    playwright_api.expect(bench.locator(".wb-report")).to_contain_text("{user_id} = 7")

    card.get_by_role("button", name="Save", exact=True).click()
    playwright_api.expect(page.locator(".toast.ok").last).to_contain_text("Account saved")
    with httpx.Client(base_url=server["base"]) as client:
        client.post("/api/v1/auth/login", json={"username": "admin", "password": PASSWORD})
        kept = client.get(f"/api/v1/trackers/{slug}").json()["account"]
        assert kept["engine"] == "custom"
        assert kept["recipe"]["login"]["username_field"] == "nick"
        assert [s["url"] for s in kept["recipe"]["steps"]] == [
            "/index.php",
            "/userdetails.php?id={user_id}",
        ]
        assert kept["recipe"]["steps"][0]["captures"] == {"user_id": r"userdetails\.php\?id=(\d+)"}
        assert kept["recipe"]["fields"]["ratio"] == {
            "step": 1,
            "kind": "label",
            "pattern": "Share ratio",
        }
        # Put back as found: other tests use this tracker without an account.
        client.headers["X-CSRF-Token"] = client.cookies["tm_csrf"]
        client.delete(f"/api/v1/trackers/{slug}/account").raise_for_status()
    assert not problems, "\n".join(problems)
    page.context.close()


def test_a_failing_engine_offers_a_recipe(browser: object, server: dict[str, str]) -> None:
    """When a built-in engine cannot find the figures, the card offers the
    workbench, started where that engine looked."""
    slug = server["read_tracker"]
    page, problems = _signed_in(browser, server, 1280)

    def failing(route: object) -> None:
        response = route.fetch()  # type: ignore[attr-defined]
        body = response.json()
        body["account"]["last_error"] = "ajax.php did not answer JSON: is this a Gazelle site?"
        route.fulfill(response=response, json=body)  # type: ignore[attr-defined]

    page.route(f"**/api/v1/trackers/{slug}", failing)
    page.goto(f"{server['base']}/settings/trackers/{slug}/account")
    card = page.locator("#site-account")
    card.get_by_role("button", name="Build a recipe from this site").click()
    playwright_api.expect(card.locator("select[aria-label='Site engine']")).to_have_value("custom")
    bench = card.locator("#workbench")
    playwright_api.expect(bench.get_by_label("Login page")).to_have_value("/login.php")
    playwright_api.expect(bench.get_by_label("Page 1 address")).to_have_value("/index.php")
    assert not problems, "\n".join(problems)
    page.context.close()


def test_adding_a_tracker_opens_its_page(browser: object, server: dict[str, str]) -> None:
    page, problems = _signed_in(browser, server, 1280)
    page.goto(f"{server['base']}/settings/trackers")
    page.locator("#tracker-add").click()
    page.locator("#dialog-body input[type=text]").first.fill("Browser Tracker")
    page.locator("#dialog-confirm").click()
    page.wait_for_url("**/settings/trackers/browser-tracker")
    playwright_api.expect(page.locator("#tracker-settings-page h1")).to_have_text("Browser Tracker")

    page.locator("#tracker-settings-page input[aria-label='Announce host']").fill(
        "t.browser.example"
    )
    page.get_by_role("button", name="Add host").click()
    playwright_api.expect(page.locator(".host-list")).to_contain_text("t.browser.example")
    page.get_by_role("button", name="Remove t.browser.example").click()
    playwright_api.expect(page.locator("#tracker-settings-page")).to_contain_text("No hosts")

    page.locator("[data-page-tab=policy]").click()
    page.get_by_label("Minimum ratio").fill("1.5")
    page.get_by_role("button", name="Save policy").click()
    playwright_api.expect(page.locator(".toast.ok").last).to_contain_text("Policy saved")
    with httpx.Client(base_url=server["base"]) as client:
        client.post("/api/v1/auth/login", json={"username": "admin", "password": PASSWORD})
        saved = client.get("/api/v1/trackers/browser-tracker").json()
    assert saved["policy"]["min_ratio"] == 1.5

    page.locator("[data-page-tab=tracker]").click()
    page.get_by_role("button", name="Delete tracker").click()
    page.locator("#dialog-confirm").click()
    page.wait_for_url("**/settings/trackers")
    playwright_api.expect(page.locator("#tracker-settings-table")).not_to_contain_text(
        "Browser Tracker"
    )
    assert not problems, "\n".join(problems)
    page.context.close()


# ── A restart under an open page ─────────────────────────────────────────


def _serve(env: dict[str, str], log: Path) -> subprocess.Popen[bytes]:
    # The child keeps its own copy of the descriptor; the parent's is closed
    # at once rather than leaked.
    with log.open("ab") as handle:
        process = subprocess.Popen(
            [*TM, "serve", "--no-poll"], env=env, stdout=handle, stderr=handle
        )
    base = f"http://{env['TM_SERVER_LISTEN']}"
    deadline = time.monotonic() + 30
    while True:
        try:
            if httpx.get(f"{base}/login", timeout=1).status_code == 200:
                return process
        except httpx.HTTPError:
            pass
        if time.monotonic() > deadline or process.poll() is not None:
            process.kill()
            pytest.fail(f"tm serve did not start:\n{log.read_text()}")
        time.sleep(0.2)


def test_a_page_rides_out_a_server_restart(
    browser: object, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Stopping the server tells the page, which closes its stream — so the
    server stops at once — then polls every ten seconds and reconnects to
    the next one by itself."""
    root = tmp_path_factory.mktemp("restart")
    env = {
        **os.environ,
        "TM_DATABASE_PATH": str(root / "tm.db"),
        "TM_LOG_LEVEL": "warn",
        "TM_SERVER_LISTEN": f"127.0.0.1:{_free_port()}",
        "TM_SECURITY_COOKIE_SECURE": "false",
        "TM_SERVER_SHUTDOWN_GRACE": "20s",
    }
    _tm(env, "migrate")
    _tm(env, "user", "set-password", stdin=f"{PASSWORD}\n{PASSWORD}\n")
    first = _serve(env, root / "serve.log")
    second: subprocess.Popen[bytes] | None = None
    try:
        page, _ = _signed_in(browser, {"base": f"http://{env['TM_SERVER_LISTEN']}"}, 1280)
        errors: list[str] = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        conn = page.locator("#conn")
        playwright_api.expect(conn).to_have_attribute("data-state", "live", timeout=10_000)

        first.send_signal(signal.SIGINT)
        stopped = time.monotonic()
        playwright_api.expect(conn).to_have_attribute("data-state", "restarting", timeout=5_000)
        first.wait(timeout=30)
        assert time.monotonic() - stopped < 5, "the page's stream held the server"

        second = _serve(env, root / "serve.log")
        # One poll interval, and a margin.
        playwright_api.expect(conn).to_have_attribute("data-state", "live", timeout=20_000)
        assert not errors, errors
        page.context.close()
    finally:
        for process in (first, second):
            if process is not None and process.poll() is None:
                process.send_signal(signal.SIGINT)
                process.wait(timeout=30)


def test_a_tracker_gets_an_identity_of_its_own(browser: object, server: dict[str, str]) -> None:
    """The common identity until it is given its own — a preset, tm's own
    — and back to the common one."""
    slug = server["read_tracker"]
    page, problems = _signed_in(browser, server, 1280)
    page.goto(f"{server['base']}/settings/trackers/{slug}/account")
    card = page.locator("#tracker-identity")
    mode = card.get_by_label("This tracker presents")
    ua = card.get_by_label("User-Agent", exact=True)
    playwright_api.expect(mode).to_have_value("common")
    playwright_api.expect(ua).to_be_disabled()

    mode.select_option("own")
    card.get_by_role("button", name="Chrome").click()
    playwright_api.expect(ua).to_have_value(re.compile(r"Chrome/\d+"))
    card.get_by_role("button", name="Save").click()
    playwright_api.expect(page.locator(".toast.ok").last).to_contain_text("Its own identity saved")
    playwright_api.expect(card.get_by_label("Headers sent")).to_contain_text("sec-ch-ua-platform")

    card.get_by_role("button", name="tm's own").click()
    card.get_by_role("button", name="Save").click()
    playwright_api.expect(card.get_by_label("Headers sent")).to_contain_text(
        "User-Agent: torrent-manager/"
    )
    with httpx.Client(base_url=server["base"]) as client:
        client.post("/api/v1/auth/login", json={"username": "admin", "password": PASSWORD})
        account = client.get(f"/api/v1/trackers/{slug}/account").json()
        assert account["identity"] == {
            "user_agent": "",
            "accept_language": "",
            "extra_headers": "",
        }

    page.reload()
    playwright_api.expect(mode).to_have_value("own")
    mode.select_option("common")
    card.get_by_role("button", name="Save").click()
    playwright_api.expect(page.locator(".toast.ok").last).to_contain_text(
        "It uses the common identity"
    )
    playwright_api.expect(ua).to_be_disabled()
    with httpx.Client(base_url=server["base"]) as client:
        client.post("/api/v1/auth/login", json={"username": "admin", "password": PASSWORD})
        assert client.get(f"/api/v1/trackers/{slug}/account").json()["identity"] is None
    assert not problems, "\n".join(problems)
    page.context.close()


def test_the_cross_seed_page(browser: object, server: dict[str, str]) -> None:
    """Start a run over chosen trackers, decide on what it found; the
    cross-seed API is answered here, as it would search real trackers."""
    page, problems = _signed_in(browser, server, 1280)
    started: list[dict] = []
    decided: list[tuple[str, dict]] = []
    match = {
        "id": 7,
        "source_key": "k",
        "instance": 1,
        "instance_name": "box",
        "source_name": "Show.S01",
        "save_path": "/data/tv",
        "tracker": {"slug": "fr", "name": "FR Tracker"},
        "title": "Show.S01.FRENCH",
        "size": 4 * 1024**3,
        "kind": "exact",
        "renamed": True,
        "state": "pending",
        "evidence": {"mapping": [["Show.S01.FRENCH/e1.mkv", "Show.S01/e1.mkv"]], "missing": []},
        "created_at": 1,
        "updated_at": 1,
    }
    failed = {
        **match,
        "id": 8,
        "title": "Other.Release",
        "state": "failed",
        "error": "the recheck found 97.0% of it, not 100.0%: removed, data untouched",
    }
    overview = {
        "active": None,
        "runs": [],
        "running": True,
        "counts": {"pending": 1},
        "trackers": [{"slug": "fr", "name": "FR Tracker"}, {"slug": "hd", "name": "HD Tracker"}],
    }

    def matches(route: object) -> None:
        pending = "state=pending" in route.request.url  # type: ignore[attr-defined]
        route.fulfill(json={"items": [match] if pending else [failed]})  # type: ignore[attr-defined]

    def start(route: object) -> None:
        started.append(json.loads(route.request.post_data))  # type: ignore[attr-defined]
        route.fulfill(status=201, json={"id": 1, "state": "running", "total": 12, "trackers": [2]})  # type: ignore[attr-defined]

    def decide(route: object) -> None:
        url = route.request.url  # type: ignore[attr-defined]
        decided.append((url.rsplit("/", 1)[-1], json.loads(route.request.post_data)))  # type: ignore[attr-defined]
        route.fulfill(json={"changed": [7, 8], "unchanged": []})  # type: ignore[attr-defined]

    page.route("**/api/v1/cross-seed", lambda route: route.fulfill(json=overview))
    page.route("**/api/v1/cross-seed/matches?*", matches)
    page.route("**/api/v1/cross-seed/runs", start)
    page.route("**/api/v1/cross-seed/matches/approve", decide)
    page.goto(f"{server['base']}/cross-seed")
    run = page.locator("#cross-seed-run")
    run.get_by_role("button", name="Start a run").click()
    playwright_api.expect(page.locator(".toast.error").last).to_contain_text("at least one tracker")
    run.get_by_label("HD Tracker").check()
    run.get_by_label("Categories").fill("tv, films")
    run.get_by_role("button", name="Start a run").click()
    playwright_api.expect(page.locator(".toast.ok").last).to_contain_text("12 contents")
    assert started == [
        {
            "trackers": ["hd"],
            "instances": [],
            "categories": ["tv", "films"],
            "torrents": True,
            "data": False,
            "again": False,
        }
    ]

    pending = page.locator("#cross-seed-pending")
    playwright_api.expect(pending).to_contain_text("Show.S01.FRENCH")
    playwright_api.expect(pending.locator(".cs-kind")).to_have_text("Exact · renamed")
    pending.locator("summary").click()
    playwright_api.expect(pending).to_contain_text("Show.S01.FRENCH/e1.mkv → Show.S01/e1.mkv")
    pending.get_by_label("Select all").check()
    pending.get_by_role("button", name="Approve selected").click()
    playwright_api.expect(page.locator(".toast.ok").last).to_contain_text("adds and rechecks")
    assert decided[0] == ("approve", {"ids": [7]})
    recent = page.locator("#cross-seed-recent")
    playwright_api.expect(recent).to_contain_text("data untouched")
    recent.get_by_role("button", name="Try again").click()
    playwright_api.expect(page.locator(".toast.ok").last).to_contain_text("Approved")
    assert decided[1] == ("approve", {"ids": [8]})

    page.goto(f"{server['base']}/settings/cross-seed")
    settings = page.locator("#cross-seed-settings")
    settings.get_by_label("Label").select_option("both")
    playwright_api.expect(settings.get_by_label("Category", exact=True)).to_be_visible()
    settings.get_by_label("Seconds between searches").fill("45")
    settings.get_by_role("button", name="Save").click()
    playwright_api.expect(page.locator(".toast.ok").last).to_contain_text(
        "Cross-seed settings saved"
    )
    with httpx.Client(base_url=server["base"]) as client:
        client.post("/api/v1/auth/login", json={"username": "admin", "password": PASSWORD})
        saved = client.get("/api/v1/cross-seed/settings").json()
        assert (saved["label"], saved["delay_s"]) == ("both", 45)
        client.headers["X-CSRF-Token"] = client.cookies["tm_csrf"]
        client.put("/api/v1/cross-seed/settings", json={**saved, "label": "tag", "delay_s": 30})
    assert not problems, "\n".join(problems)
    page.context.close()


def test_an_instance_gets_ssh_for_cross_seed(browser: object, server: dict[str, str]) -> None:
    """The key to install, the settings saved, and a test's report; the test
    endpoint is answered here — there is no SSH host to reach."""
    page, problems = _signed_in(browser, server, 1280)
    tested: list[str] = []

    def test(route: object) -> None:
        tested.append(route.request.url)  # type: ignore[attr-defined]
        route.fulfill(  # type: ignore[attr-defined]
            json={
                "ok": False,
                "host_key": "ssh-ed25519 AAAAhostkey",
                "checks": [
                    {"name": "connection", "ok": True, "detail": "ssh-ed25519 AAAAhostkey"},
                    {
                        "name": "link folder /data/xs",
                        "ok": False,
                        "detail": "cannot hardlink in /data/xs: Operation not supported",
                    },
                ],
            }
        )

    page.route("**/api/v1/instances/*/ssh/test", test)
    page.goto(f"{server['base']}/settings/instances")
    card = page.locator("#instance-ssh")
    playwright_api.expect(card.get_by_label("tm public key")).to_contain_text("ssh-ed25519 ")
    card.get_by_label("SSH host").fill("seedbox.example")
    card.get_by_label("SSH user").fill("tm")
    card.get_by_label("Path mappings").fill("/data => /mnt/data")
    card.get_by_label("Link folder").fill("/elsewhere/xs")
    card.get_by_role("button", name="Save").click()
    playwright_api.expect(page.locator(".toast.error").last).to_contain_text("no mapping covers")
    card.get_by_label("Link folder").fill("/data/xs")
    card.get_by_role("button", name="Save").click()
    playwright_api.expect(page.locator(".toast.ok").last).to_contain_text("SSH saved")
    card.get_by_role("button", name="Test").click()
    playwright_api.expect(card.locator(".ssh-checks li.bad")).to_contain_text(
        "Operation not supported"
    )
    playwright_api.expect(card).to_contain_text("Host key recorded: ssh-ed25519 AAAAhostkey")
    assert len(tested) == 1

    page.goto(f"{server['base']}/cross-seed")
    data = page.locator("#cross-seed-run").get_by_label("Their data folders, over SSH")
    if page.locator("#cross-seed-run form").count():
        playwright_api.expect(data).to_be_enabled()
    with httpx.Client(base_url=server["base"]) as client:
        client.post("/api/v1/auth/login", json={"username": "admin", "password": PASSWORD})
        instance = client.get("/api/v1/instances").json()["items"][0]["id"]
        saved = client.get(f"/api/v1/instances/{instance}/ssh").json()
        assert (saved["host"], saved["link_dir"]) == ("seedbox.example", "/data/xs")
        client.headers["X-CSRF-Token"] = client.cookies["tm_csrf"]
        client.put(f"/api/v1/instances/{instance}/ssh", json={}).raise_for_status()
    unexpected = [p for p in problems if "/ssh" not in p and "status of 422" not in p]
    assert not unexpected, "\n".join(unexpected)
    page.context.close()
