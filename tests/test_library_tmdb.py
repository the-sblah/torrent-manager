"""TMDB: matching, the lookup worker, the key, and posters — against a fake
TMDB, so nothing here reaches the network."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from tm.library.lookup import TmdbLookup, confident
from tm.models import Torrent
from tm.store import Store, TmdbCandidate, TmdbTarget
from tm.tmdb import TmdbClient

KEY = "0123456789abcdef0123456789abcdef"

MOVIES = {
    # query → results
    "boss level": [
        {
            "id": 1,
            "title": "Boss Level",
            "release_date": "2021-03-05",
            "popularity": 50,
            "poster_path": "/boss.jpg",
        },
        {"id": 2, "title": "Boss Level", "release_date": "2020-01-01", "popularity": 10},
    ],
    "big movie": [
        {"id": 3, "title": "The Big Movie", "release_date": "2024-01-01", "popularity": 5}
    ],
    "nothing": [],
}
DETAILS = {
    ("movie", 1): {
        "id": 1,
        "title": "Boss Level",
        "release_date": "2021-03-05",
        "overview": "Full overview.",
        "poster_path": "/boss.jpg",
    },
    ("movie", 2): {
        "id": 2,
        "title": "Boss Level",
        "release_date": "2020-01-01",
        "overview": "The 2020 one.",
    },
    ("tv", 27008): {
        "id": 27008,
        "name": "Some Anime",
        "first_air_date": "2009-04-05",
        "overview": "An anime.",
        "poster_path": "/anime.jpg",
    },
}


class FakeTmdb:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.refuse = False
        # Answer every API request with this status, as TMDB does when down.
        self.fail_with = 0

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "image.tmdb.org":
            return httpx.Response(200, content=b"\x89PNG poster")
        if self.refuse:
            return httpx.Response(401, json={"status_message": "Invalid API key"})
        if self.fail_with:
            return httpx.Response(self.fail_with)
        path = request.url.path.removeprefix("/3")
        if path.startswith("/search/"):
            return httpx.Response(
                200, json={"results": MOVIES.get(request.url.params["query"].lower(), [])}
            )
        kind, _, tmdb_id = path.strip("/").partition("/")
        found = DETAILS.get((kind, int(tmdb_id)))
        return httpx.Response(200, json=found) if found else httpx.Response(404)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def calls(self, prefix: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.removeprefix("/3").startswith(prefix)]


def target(title: str, year: int = 0, kind: str = "movie") -> TmdbTarget:
    return TmdbTarget(
        id=1, kind=kind, title=title, year=year, tmdb_id=0, tmdb_type="", locked=False
    )


def result(title: str, year: int, tmdb_id: int = 1, original: str = "") -> TmdbCandidate:
    return TmdbCandidate(
        tmdb_id=tmdb_id, tmdb_type="movie", title=title, year=year, original_title=original
    )


# ── What counts as a confident match ─────────────────────────────────────


def test_one_title_in_the_right_year_is_confident() -> None:
    assert (
        confident(
            target("Boss Level", 2020),
            [result("Boss Level", 2021, 1), result("Boss Level", 2020, 2)],
        ).tmdb_id
        == 2
    )


def test_two_of_the_same_title_without_a_year_is_not() -> None:
    assert (
        confident(
            target("Boss Level"), [result("Boss Level", 2021, 1), result("Boss Level", 2020, 2)]
        )
        is None
    )


def test_a_different_title_is_never_confident() -> None:
    assert confident(target("Big Movie", 2024), [result("The Big Movie", 2024)]) is None


def test_the_original_title_counts() -> None:
    assert (
        confident(target("Amelie", 2001), [result("Le Fabuleux Destin", 2001, original="Amélie")])
        is not None
    )


def test_a_series_year_that_is_a_seasons_still_matches_one_title() -> None:
    show = target("Silo", 2024, kind="series")
    assert confident(show, [result("Silo", 2023)]) is not None


# ── The worker ───────────────────────────────────────────────────────────


@pytest.fixture
async def fake(store: Store):
    await store.set_tmdb(api_key=KEY)
    return FakeTmdb()


@pytest.fixture
def lookup(store: Store, fake: FakeTmdb, tmp_path: Path) -> TmdbLookup:
    return TmdbLookup(store, tmp_path / "posters", transport=fake.transport(), pace=0)


async def file(store: Store, seeded, name: str, path: str, infohash: str) -> int:
    await store.upsert_torrents(seeded["a"].id, [Torrent(hash=infohash, name=name)])
    await store.sync_held_releases()
    rid = await store.fetch_value(
        "SELECT release_id FROM release_hashes WHERE infohash = ?", (infohash,)
    )
    await store.assign_releases([rid], (await store.resolve_category(path)).id)
    return int(await store.fetch_value("SELECT work_id FROM releases WHERE id = ?", (rid,)))


async def state(store: Store, work: int) -> tuple:
    return tuple(
        await store.fetch_one(
            "SELECT title, year, tmdb_id, tmdb_state, overview FROM works WHERE id = ?", (work,)
        )
    )


async def test_a_confident_search_is_applied_with_details(
    store: Store, seeded, lookup, fake
) -> None:
    work = await file(store, seeded, "Boss.Level.2021.1080p", "video/movies", "e" * 40)
    await lookup.once()
    assert await state(store, work) == ("Boss Level", 2021, 1, "matched", "Full overview.")
    assert fake.calls("/movie/1"), "details, not only the search result"


async def test_an_ambiguous_search_keeps_candidates(store: Store, seeded, lookup) -> None:
    work = await file(store, seeded, "Boss Level 1080p", "video/movies", "e" * 40)
    await lookup.once()
    assert (await state(store, work))[3] == "ambiguous"
    assert [c.tmdb_id for c in await store.tmdb_candidates(work)] == [1, 2], "most popular first"


async def test_no_result_at_all_is_none(store: Store, seeded, lookup) -> None:
    work = await file(store, seeded, "Nothing.2020.1080p", "video/movies", "e" * 40)
    await lookup.once()
    assert (await state(store, work))[3] == "none"


async def test_a_known_id_needs_no_search(store: Store, seeded, lookup, fake) -> None:
    work = await file(store, seeded, "Some.Anime.S01E01", "video/series", "e" * 40)
    rid = await store.fetch_value("SELECT id FROM releases WHERE work_id = ?", (work,))
    await store.seed_tmdb({rid: (27008, "tv")})
    await lookup.once()
    assert await state(store, work) == ("Some Anime", 2009, 27008, "matched", "An anime.")
    assert not fake.calls("/search/")


async def test_a_renamed_title_survives_a_match(store: Store, seeded, lookup) -> None:
    """Matched through a known id — so the lookup does apply — a work edited
    by hand keeps its title and still gets the rest."""
    work = await file(store, seeded, "Boss.Level.2021.1080p", "video/movies", "e" * 40)
    await store.update_work(work, title="Boss Level (director's cut)")
    rid = await store.fetch_value("SELECT id FROM releases WHERE work_id = ?", (work,))
    await store.seed_tmdb({rid: (1, "movie")})
    await lookup.once()
    assert await state(store, work) == (
        "Boss Level (director's cut)",
        2021,
        1,
        "matched",
        "Full overview.",
    )


async def test_a_picked_match_retitles_even_a_renamed_work(store: Store, seeded, lookup) -> None:
    work = await file(store, seeded, "Boss.Level.2021.1080p", "video/movies", "e" * 40)
    await store.update_work(work, title="Whatever")
    await lookup.pick(work, "movie", 2)
    assert (await state(store, work))[:3] == ("Boss Level", 2020, 2)


async def test_a_matched_work_still_catches_releases_under_its_parsed_name(
    store: Store, seeded, lookup
) -> None:
    work = await file(store, seeded, "Big.Movie.2024.1080p.X", "video/movies", "e" * 40)
    await lookup.pick(work, "movie", 1)
    again = await file(store, seeded, "Big.Movie.2024.2160p.Y", "video/movies", "f" * 40)
    assert again == work


async def test_nothing_happens_without_a_key(store: Store, seeded, fake, tmp_path) -> None:
    await store.clear_tmdb()
    await file(store, seeded, "Boss.Level.2021.1080p", "video/movies", "e" * 40)
    assert await TmdbLookup(store, tmp_path, transport=fake.transport(), pace=0).once() == 0
    assert not fake.requests


async def test_a_refused_key_stops_the_pass(store: Store, seeded, lookup, fake) -> None:
    await file(store, seeded, "Boss.Level.2021.1080p", "video/movies", "e" * 40)
    await file(store, seeded, "Nothing.2020.1080p", "video/movies", "f" * 40)
    fake.refuse = True
    assert await lookup.once() == 0, "nothing looked at: the loop waits the full interval"
    assert len(fake.requests) == 1, "stopped at the first refusal"
    assert (await store.tmdb_backlog())["pending"] == 2, "left for the next pass"
    assert "refused" in lookup.error

    fake.refuse = False
    assert await lookup.once() == 2
    assert lookup.error == "", "a pass that gets through clears it"


# ── The key ──────────────────────────────────────────────────────────────


async def test_the_key_is_sealed_and_never_shown(store: Store) -> None:
    await store.set_tmdb(api_key=KEY, language="en-US")
    raw = await store.fetch_value("SELECT api_key_enc FROM tmdb WHERE id = 1")
    assert KEY.encode() not in raw
    shown = (await store.get_tmdb()).as_json()
    assert KEY not in str(shown) and shown["api_key_set"]


async def test_an_empty_key_keeps_the_stored_one(store: Store) -> None:
    await store.set_tmdb(api_key=KEY)
    await store.set_tmdb(language="de-DE")
    cfg = await store.get_tmdb()
    assert (cfg.api_key, cfg.language) == (KEY, "de-DE")


async def test_a_v4_token_is_a_header_and_a_v3_key_a_parameter(fake: FakeTmdb) -> None:
    for credential in ("eyJhbGciOiJIUzI1NiJ9.token", KEY):
        client = TmdbClient(credential, transport=fake.transport(), pace=0)
        await client.search("movie", "nothing")
        await client.poster("/boss.jpg")
        await client.aclose()
    v4_search, v4_image, v3_search, v3_image = fake.requests[-4:]
    assert (
        v4_search.headers["authorization"].startswith("Bearer ")
        and "api_key" not in v4_search.url.params
    )
    assert v3_search.url.params["api_key"] == KEY and "authorization" not in v3_search.headers
    for image in (v4_image, v3_image):
        assert "authorization" not in image.headers and "api_key" not in image.url.params, (
            "the image CDN is sent no credential"
        )


# ── Posters ──────────────────────────────────────────────────────────────


async def test_a_poster_is_fetched_once(store: Store, seeded, lookup, fake, tmp_path) -> None:
    work = await file(store, seeded, "Boss.Level.2021.1080p", "video/movies", "e" * 40)
    await lookup.once()
    first = await lookup.poster(work)
    second = await lookup.poster(work)
    assert first == second and first.read_bytes() == b"\x89PNG poster"
    assert len([r for r in fake.requests if r.url.host == "image.tmdb.org"]) == 1


async def test_a_poster_path_is_checked_before_it_becomes_a_file_name(
    store: Store, seeded, lookup
) -> None:
    work = await file(store, seeded, "Boss.Level.2021.1080p", "video/movies", "e" * 40)
    await store.execute("UPDATE works SET poster_path = '/../../etc/passwd' WHERE id = ?", (work,))
    assert await lookup.poster(work) is None


# ── Over HTTP ────────────────────────────────────────────────────────────


async def test_settings_over_http_never_return_the_key(client: httpx.AsyncClient) -> None:
    assert (await client.get("/api/v1/library/tmdb")).json()["configured"] is False
    saved = await client.put("/api/v1/library/tmdb", json={"api_key": KEY})
    assert saved.status_code == 200 and KEY not in saved.text
    body = (await client.get("/api/v1/library/tmdb")).json()
    assert body["api_key_set"] and KEY not in str(body)
    assert set(body["backlog"]) == {"pending", "matched", "ambiguous", "none"}


# ── What was looping ─────────────────────────────────────────────────────


async def test_an_id_tmdb_no_longer_has_falls_back_to_a_search(
    store: Store, seeded, lookup, fake
) -> None:
    """The catalogue's id was deleted or merged on TMDB: 404. It used to be
    logged and left pending, and retried every few seconds for ever."""
    work = await file(store, seeded, "Boss.Level.2021.1080p", "video/movies", "e" * 40)
    rid = await store.fetch_value("SELECT id FROM releases WHERE work_id = ?", (work,))
    await store.seed_tmdb({rid: (999999, "movie")})
    await lookup.once()
    assert await state(store, work) == ("Boss Level", 2021, 1, "matched", "Full overview.")
    assert fake.calls("/movie/999999") and fake.calls("/search/movie")


async def test_a_gone_id_with_nothing_to_find_settles_and_is_not_retried(
    store: Store, seeded, lookup, fake
) -> None:
    work = await file(store, seeded, "Nothing.2020.1080p", "video/movies", "e" * 40)
    rid = await store.fetch_value("SELECT id FROM releases WHERE work_id = ?", (work,))
    await store.seed_tmdb({rid: (999999, "movie")})
    await lookup.once()
    assert (await state(store, work))[2:4] == (0, "none")
    before = len(fake.requests)
    assert await lookup.once() == 0, "nothing left to look at"
    assert len(fake.requests) == before


async def test_a_failure_that_may_pass_backs_off(store: Store, seeded, lookup, fake) -> None:
    work = await file(store, seeded, "Boss.Level.2021.1080p", "video/movies", "e" * 40)
    fake.fail_with = 500
    assert await lookup.once() == 1
    assert (await state(store, work))[3] == "", "still to look up, just not now"
    before = len(fake.requests)
    assert await lookup.once() == 0, "not tried again straight away"
    assert len(fake.requests) == before


async def test_look_it_up_again_clears_the_back_off(store: Store, seeded, lookup, fake) -> None:
    work = await file(store, seeded, "Boss.Level.2021.1080p", "video/movies", "e" * 40)
    fake.fail_with = 500
    await lookup.once()
    fake.fail_with = 0
    await store.reset_tmdb(work)
    await lookup.once()
    assert (await state(store, work))[3] == "matched"
