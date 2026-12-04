"""The disk scan: library folders matched to live torrents by inode."""

from __future__ import annotations

import os
from pathlib import Path

import httpx
import pytest

from tm.config import Disk
from tm.library.disk import DiskScan, Root, live_inodes, parse_pairs, scan_root, translate
from tm.models import Instance, Torrent, Tracker
from tm.store import Store, WorkFilter


def write(path: Path, size: int = 10) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


def test_translate_takes_the_longest_prefix() -> None:
    mapping = parse_pairs(["/data=/media", "/data/Downloads=/dl"])
    assert translate("/data/Films/x.mkv", mapping) == "/media/Films/x.mkv"
    assert translate("/data/Downloads/x", mapping) == "/dl/x"
    assert translate("/database/x", mapping) == "/database/x", "a prefix is a whole segment"
    assert translate("/other/x", mapping) == "/other/x"


def test_parse_pairs_refuses_a_half_pair() -> None:
    with pytest.raises(ValueError, match="left=right"):
        parse_pairs(["/data"])


def test_scan_root_groups_by_kind_and_finds_unseeded_files(tmp_path: Path) -> None:
    series = tmp_path / "Series"
    seeded = write(series / "The Wire" / "Season 1" / "e01.mkv")
    write(series / "The Wire" / "Season 1" / "e02.mkv")
    write(series / "The Wire" / "Season 1" / "e02.nfo")
    write(series / "The Wire" / "Season 2" / "e01.mkv")
    torrent = tmp_path / "torrents" / "The.Wire.S01E01.mkv"
    torrent.parent.mkdir()
    os.link(seeded, torrent)

    live, walked, missing = live_inodes([str(torrent), str(tmp_path / "gone")])
    assert (walked, missing) == (2, 1)
    items = scan_root(Root(str(series), 7, "series"), "Series", [".mkv"], live)

    assert [i.path for i in items] == ["Series/The Wire/Season 1", "Series/The Wire/Season 2"]
    first, second = items
    assert (first.name, first.title_hint) == ("The Wire - Season 1", "The Wire")
    assert (first.file_count, first.unseeded_files) == (2, 1), "the .nfo is not media"
    assert (second.file_count, second.unseeded_files) == (1, 1)
    assert first.subcategory_id == 7


def test_scan_root_names_a_film_by_its_folder_or_file(tmp_path: Path) -> None:
    films = tmp_path / "Films"
    write(films / "1917 (2019)" / "1917.mkv")
    write(films / "Loose File (2001).mkv")
    items = scan_root(Root(str(films), 1, "movie"), "Films", [".mkv"], set())
    assert sorted(i.name for i in items) == ["1917 (2019)", "Loose File (2001)"]


async def _setup(store: Store, tmp_path: Path) -> tuple[DiskScan, Path, Path]:
    """A library with two films, one of them hardlinked into a torrent on
    a tracker that later retires."""
    library = tmp_path / "media" / "Films"
    downloads = tmp_path / "media" / "Downloads"
    held = write(library / "Held (2020)" / "held.mkv", 4096)
    write(library / "Orphan (2019)" / "orphan.mkv", 4096)
    (downloads / "Held.2020.1080p").mkdir(parents=True)
    os.link(held, downloads / "Held.2020.1080p" / "held.mkv")

    instance = await store.create_instance(
        Instance(name="box", base_url="http://a.test", username="u", password="p")
    )
    tracker = await store.upsert_tracker(Tracker(slug="hd", name="HD"))
    await store.upsert_torrents(
        instance.id,
        [
            Torrent(
                hash="aaaa1111",
                name="Held.2020.1080p",
                size=4096,
                state="stalledUP",
                save_path="/data/Downloads",
            )
        ],
    )
    await store.execute("UPDATE torrents SET tracker_id = ?", (tracker,))
    movies = await store.resolve_category("video/movies")
    await store.set_tracker_subcategories(tracker, {movies.id: "allowed"})
    cfg = Disk(roots=[f"{library}=video/movies"], path_map=[f"/data={tmp_path / 'media'}"])
    return DiskScan(store, cfg), library, downloads


async def test_an_unseeded_folder_becomes_a_filed_disk_release(
    store: Store, tmp_path: Path
) -> None:
    scanner, _, _ = await _setup(store, tmp_path)
    report = await scanner.once()

    assert report.torrents == 1 and report.missing == 0
    assert {i.name: i.unseeded_files for i in report.items} == {
        "Held (2020)": 0,
        "Orphan (2019)": 1,
    }
    page = await store.works_page(WorkFilter(unseeded=True))
    assert [(w.title, w.year) for w in page.items] == [("Orphan", 2019)]
    assert page.items[0].unseeded_size > 0
    assert page.items[0].trackers.missing == 1, "allowed on the tracker, and not on it"
    status = await store.disk_status()
    assert (status.items, status.unseeded_items, status.error) == (2, 1, "")


async def test_a_retired_tracker_is_no_live_copy(store: Store, tmp_path: Path) -> None:
    scanner, _, _ = await _setup(store, tmp_path)
    tracker = await store.get_tracker("hd")
    await store.set_tracker_retired(tracker.id, True)
    await scanner.once()

    page = await store.works_page(WorkFilter(unseeded=True, sort="title"))
    assert [w.title for w in page.items] == ["Held", "Orphan"]
    assert page.items[0].trackers.missing == 0, "a retired tracker is not counted"
    assert (await store.get_tracker("hd")).retired


async def test_a_folder_seeded_again_loses_its_release(store: Store, tmp_path: Path) -> None:
    scanner, library, downloads = await _setup(store, tmp_path)
    await scanner.once()
    os.link(library / "Orphan (2019)" / "orphan.mkv", downloads / "Held.2020.1080p" / "orphan.mkv")
    await scanner.once()

    assert (await store.works_page(WorkFilter(unseeded=True))).total == 0
    assert (await store.works_page(WorkFilter())).total == 0, "the empty work is pruned"


async def test_a_vanished_folder_loses_its_release(store: Store, tmp_path: Path) -> None:
    scanner, library, _ = await _setup(store, tmp_path)
    await scanner.once()
    (library / "Orphan (2019)" / "orphan.mkv").unlink()
    (library / "Orphan (2019)").rmdir()
    await scanner.once()
    assert (await store.disk_status()).items == 1
    assert (await store.works_page(WorkFilter(unseeded=True))).total == 0


async def test_an_empty_root_is_refused_rather_than_emptying_the_library(
    store: Store, tmp_path: Path
) -> None:
    scanner, _library, _ = await _setup(store, tmp_path)
    await scanner.once()
    empty = tmp_path / "unmounted"
    empty.mkdir()
    scanner.cfg.roots = [f"{empty}=video/movies"]
    with pytest.raises(FileNotFoundError):
        await scanner.once()
    assert (await store.disk_status()).error
    assert (await store.works_page(WorkFilter(unseeded=True))).total == 1


async def test_the_api(client: httpx.AsyncClient, store: Store) -> None:
    await store.upsert_tracker(Tracker(slug="gone", name="Gone"))
    status = (await client.get("/api/v1/library/disk")).json()
    assert status["enabled"] is False and status["items"] == 0
    assert (await client.post("/api/v1/library/disk/run")).status_code == 422

    retired = await client.put("/api/v1/trackers/gone/retired", json={"retired": True})
    assert retired.status_code == 200 and retired.json()["retired"] is True
    works = await client.get("/api/v1/library/works", params={"unseeded": "1", "sort": "-unseeded"})
    assert works.status_code == 200 and works.json()["total"] == 0
