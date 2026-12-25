"""Cross-seed over SSH: the path mapping, and the storage against a real
SSH server — asyncssh's own, in-process, its SFTP chrooted to a temporary
folder that stands for the host's disk."""

from __future__ import annotations

import os
import subprocess
import sys

import asyncssh
import pytest

from tm.crossseed import ssh as tm_ssh
from tm.crossseed.paths import PathMap, join
from tm.models import Instance, InstanceSSH
from tm.store import InvalidError, Store

# ── Paths ────────────────────────────────────────────────────────────────


def test_the_longest_mapping_wins() -> None:
    paths = PathMap.parse("/downloads => /mnt/pool/dl\n/downloads/tv => /mnt/tv\n/data")
    assert paths.to_host("/downloads/films/a.mkv") == "/mnt/pool/dl/films/a.mkv"
    assert paths.to_host("/downloads/tv/Show/e1.mkv") == "/mnt/tv/Show/e1.mkv"
    assert paths.to_host("/data/x") == "/data/x", "a line alone maps a path to itself"
    with pytest.raises(ValueError, match="no mapping covers /elsewhere"):
        paths.to_host("/elsewhere/x")
    with pytest.raises(ValueError, match="not an absolute path"):
        PathMap.parse("downloads => /x")


def test_a_path_cannot_climb_out() -> None:
    assert join("/links", "hd", "Show/e1.mkv") == "/links/hd/Show/e1.mkv"
    with pytest.raises(ValueError, match="leaves"):
        join("/links", "hd", "../../etc/passwd")


async def test_ssh_settings_are_checked(store: Store) -> None:
    box = await store.create_instance(
        Instance(name="box", base_url="http://box.test", username="u", password="p")
    )
    with pytest.raises(InvalidError, match="user is needed"):
        await store.set_instance_ssh(box.id, InstanceSSH(host="h"))
    with pytest.raises(InvalidError, match="no mapping covers"):
        await store.set_instance_ssh(
            box.id, InstanceSSH(host="h", user="u", mappings="/dl => /mnt", link_dir="/x")
        )
    saved = await store.set_instance_ssh(
        box.id,
        InstanceSSH(host=" h ", user="u", mappings=" /dl => /mnt \n\n", data_roots="/dl/lib\n"),
    )
    assert (saved.host, saved.mappings, saved.data_roots) == ("h", "/dl => /mnt", "/dl/lib")
    await store.save_host_key(box.id, "ssh-ed25519 AAAA")
    kept = await store.set_instance_ssh(box.id, saved.model_copy(update={"user": "v"}))
    assert kept.host_key == "ssh-ed25519 AAAA", "the same host keeps its key"
    moved = await store.set_instance_ssh(box.id, saved.model_copy(update={"port": 2222}))
    assert moved.host_key == "", "another host or port is tested afresh"


# ── Against an SSH server ────────────────────────────────────────────────


@pytest.fixture
async def host(tmp_path, store: Store):
    """An SSH server whose SFTP root is tmp_path/disk, accepting tm's key."""
    disk = tmp_path / "disk"
    (disk / "library" / "Show.S01").mkdir(parents=True)
    (disk / "library" / "Show.S01" / "e1.mkv").write_bytes(b"x" * 1000)
    (disk / "library" / "Show.S01" / "e2.mkv").write_bytes(b"y" * 2000)
    (disk / "library" / "Movie.mkv").write_bytes(b"z" * 3000)
    (disk / "links").mkdir()
    os.symlink(disk / "library" / "Movie.mkv", disk / "library" / "Alias.mkv")

    public = await tm_ssh.public_key(store)
    server_key = asyncssh.generate_private_key("ssh-ed25519")
    server = await asyncssh.listen(
        "127.0.0.1",
        0,
        server_host_keys=[server_key],
        authorized_client_keys=asyncssh.import_authorized_keys(public + "\n"),
        sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=str(disk).encode()),
        allow_scp=False,
    )
    port = server.sockets[0].getsockname()[1]
    box = await store.create_instance(
        Instance(name="box", base_url="http://box.test", username="u", password="p")
    )
    await store.set_instance_ssh(
        box.id,
        InstanceSSH(
            host="127.0.0.1",
            port=port,
            user="tm",
            mappings="/data => /",
            data_roots="/data/library",
            link_dir="/data/links",
        ),
    )
    yield {"disk": disk, "instance": box.id, "server_key": server_key, "port": port}
    server.close()
    await server.wait_closed()


async def test_a_test_records_the_host_key_and_checks_everything(store: Store, host) -> None:
    report = await tm_ssh.check(store, host["instance"])
    assert report["ok"], report
    expected = " ".join(host["server_key"].export_public_key("openssh").decode().split()[:2])
    assert report["host_key"] == expected
    assert (await store.instance_ssh(host["instance"])).host_key == expected
    names = [c["name"] for c in report["checks"]]
    assert names == ["connection", "data root /data/library", "link folder /data/links"]
    assert list((host["disk"] / "links").iterdir()) == [], "the link test leaves nothing"


async def test_another_host_key_is_refused(store: Store, host) -> None:
    await store.save_host_key(host["instance"], "ssh-ed25519 " + "A" * 68)
    ssh = await store.instance_ssh(host["instance"])
    with pytest.raises(tm_ssh.SSHError, match="another host key"):
        async with tm_ssh.Storage(store, host["instance"], ssh):
            pass


async def test_without_a_recorded_key_only_a_test_connects(store: Store, host) -> None:
    ssh = await store.instance_ssh(host["instance"])
    with pytest.raises(tm_ssh.SSHError, match="test the SSH connection first"):
        async with tm_ssh.Storage(store, host["instance"], ssh):
            pass


async def test_listing_walking_and_linking(store: Store, host) -> None:
    await tm_ssh.check(store, host["instance"])
    ssh = await store.instance_ssh(host["instance"])
    disk = host["disk"]
    async with tm_ssh.Storage(store, host["instance"], ssh) as storage:
        entries = await storage.entries("/data/library")
        assert [(e.name, e.is_dir) for e in entries] == [("Movie.mkv", False), ("Show.S01", True)]
        assert await storage.walk("/data/library/Show.S01") == [
            ("Show.S01/e1.mkv", 1000),
            ("Show.S01/e2.mkv", 2000),
        ]
        assert await storage.walk("/data/library/Movie.mkv") == [("Movie.mkv", 3000)]
        await storage.link("/data/library/Show.S01/e1.mkv", "/data/links/hd/Show/E01.mkv")
        with pytest.raises(tm_ssh.SSHError, match="already there"):
            await storage.link("/data/library/Show.S01/e2.mkv", "/data/links/hd/Show/E01.mkv")
        made = list(storage.made)
    linked = disk / "links" / "hd" / "Show" / "E01.mkv"
    assert linked.stat().st_ino == (disk / "library" / "Show.S01" / "e1.mkv").stat().st_ino
    async with tm_ssh.Storage(store, host["instance"], ssh) as storage:
        assert await storage.unlink(made) == []
    assert not linked.exists()
    assert (disk / "library" / "Show.S01" / "e1.mkv").read_bytes() == b"x" * 1000


# ── Runs over SSH: partial matches, data folders ─────────────────────────

from tests.fake_crossseed import FakeIndexer, FakeInstance, build_torrent  # noqa: E402
from tm.content.keys import keys_from  # noqa: E402
from tm.crossseed.worker import CrossSeed, plan_sources  # noqa: E402
from tm.models import (  # noqa: E402
    CONTENT_OK,
    Content,
    CrossSeedFilters,
    CrossSeedSettings,
    Torrent,
    Tracker,
)
from tm.qbit import Pool  # noqa: E402
from tm.torrentfile import parse_meta  # noqa: E402

E1, E2 = "first episode " * 8000, "second episode " * 8000


async def _no_sleep(_: float) -> None:
    return None


@pytest.fixture
async def linked(host, store: Store):
    """The SSH host's disk holds a season qBittorrent seeds from /data/tv,
    and a film in the library no torrent holds."""
    disk = host["disk"]
    (disk / "tv" / "Show.S01").mkdir(parents=True)
    (disk / "tv" / "Show.S01" / "e1.mkv").write_text(E1)
    (disk / "tv" / "Show.S01" / "e2.mkv").write_text(E2)
    files = [("e1.mkv", len(E1)), ("e2.mkv", len(E2))]
    held = build_torrent("Show.S01", files, tracker="home")
    held_hash = parse_meta(held).infohash
    await store.upsert_torrents(
        host["instance"],
        [
            Torrent(
                hash=held_hash,
                name="Show.S01",
                size=len(E1) + len(E2),
                progress=1.0,
                save_path="/data/tv",
            )
        ],
    )
    keys = keys_from(parse_meta(held))
    await store.save_content(
        Content(
            infohash=held_hash,
            status=CONTENT_OK,
            algo=1,
            layout_key=keys.layout,
            piece_digest=keys.piece_digest,
            file_count=2,
            content_size=keys.content_size,
        )
    )
    fr = await store.upsert_tracker(Tracker(slug="fr", name="FR", prowlarr_id=1))
    await store.set_cross_seed_settings(CrossSeedSettings(partial=True, min_size_bytes=0))
    await tm_ssh.check(store, host["instance"])
    qbit = FakeInstance(root=disk)
    qbit.hold(held_hash, held, "/data/tv", [E1, E2])
    indexer = FakeIndexer()
    pool = Pool(transport=qbit.transport())
    worker = CrossSeed(store, None, pool, indexer, 5.0, sleep=_no_sleep)
    yield {**host, "qbit": qbit, "indexer": indexer, "worker": worker, "fr": fr, "files": files}
    await pool.aclose()


async def _run(world, store: Store, *, data: bool = False, ticks: int = 8) -> None:
    filters = CrossSeedFilters(data=data, torrents=not data)
    sources = await plan_sources(store, filters, 0)
    await store.create_cross_seed_run([world["fr"]], filters, True, sources)
    for _ in range(ticks):
        await world["worker"].tick()


async def _approve_and_settle(world, store: Store, ticks: int = 6):
    [match] = await store.cross_seed_matches(states=["pending"])
    await store.set_cross_seed_match(match.id, "approved")
    for _ in range(ticks):
        await world["worker"].tick()
    return await store.cross_seed_match(match.id)


async def test_a_partial_match_is_linked_rechecked_and_started(linked, store: Store) -> None:
    release = build_torrent("Show.S01", [*linked["files"], ("Show.S01.srt", 120)], tracker="fr")
    linked["qbit"].contents[parse_meta(release).infohash] = [E1, E2, "subtitles"]
    linked["indexer"].releases = [("fr", "Show.S01 FR", release)]
    await _run(linked, store)
    [pending] = await store.cross_seed_matches(states=["pending"])
    assert pending.kind == "partial"
    assert pending.evidence["missing"] == [["Show.S01/Show.S01.srt", 120]]

    done = await _approve_and_settle(linked, store)
    assert done.state == "seeding", done.error
    disk = linked["disk"]
    link = disk / "links" / "fr" / "Show.S01" / "e1.mkv"
    assert link.stat().st_ino == (disk / "tv" / "Show.S01" / "e1.mkv").stat().st_ino
    added = linked["qbit"].added[0]
    assert added["savepath"] == "/data/links/fr" and added["stopped"] == "true"
    assert not [c for c in linked["qbit"].calls if c[0] == "torrents/renameFile"]
    assert done.evidence["links"] == [
        "/links/fr/Show.S01/e1.mkv",
        "/links/fr/Show.S01/e2.mkv",
    ]


async def test_a_partial_match_that_fails_its_recheck_takes_its_links_away(
    linked, store: Store
) -> None:
    release = build_torrent("Show.S01", [*linked["files"], ("Show.S01.srt", 120)], tracker="fr")
    # The same sizes, other bytes.
    linked["qbit"].contents[parse_meta(release).infohash] = ["x" * len(E1), E2, "subtitles"]
    linked["indexer"].releases = [("fr", "Show.S01 FR", release)]
    await _run(linked, store)
    done = await _approve_and_settle(linked, store)
    assert done.state == "failed" and "data untouched" in done.error
    disk = linked["disk"]
    assert not (disk / "links" / "fr" / "Show.S01" / "e1.mkv").exists()
    assert (disk / "tv" / "Show.S01" / "e1.mkv").read_text() == E1


async def test_without_partial_matching_a_missing_file_is_no_match(linked, store: Store) -> None:
    await store.set_cross_seed_settings(CrossSeedSettings(partial=False, min_size_bytes=0))
    release = build_torrent("Show.S01", [*linked["files"], ("Show.S01.srt", 120)], tracker="fr")
    linked["indexer"].releases = [("fr", "Show.S01 FR", release)]
    await _run(linked, store)
    assert [m.state for m in await store.cross_seed_matches()] == ["no_match"]


async def test_a_data_folder_is_searched_and_its_match_linked(linked, store: Store) -> None:
    disk = linked["disk"]
    (disk / "library" / "Movie.2024").mkdir()
    film = "a film " * 300
    (disk / "library" / "Movie.2024" / "Movie.2024.mkv").write_text(film)
    # Show.S01 in the library is a torrent's? No: the torrent's is /data/tv.
    sources = await plan_sources(store, CrossSeedFilters(data=True, torrents=False), 0)
    names = [s[3] for s in sources]
    assert names == ["Movie.2024", "Movie.mkv", "Show.S01"], "symlinks left out"

    release = build_torrent("Movie.2024.mkv", [("x", len(film))], tracker="fr", single=True)
    linked["qbit"].contents[parse_meta(release).infohash] = [film]
    linked["indexer"].releases = [("fr", "Movie 2024", release)]
    await _run(linked, store, data=True, ticks=10)
    queries = [s.query for s in linked["indexer"].searches]
    assert "Movie.2024" in queries and "Movie" in queries, "a file's name without extension"
    [pending] = await store.cross_seed_matches(states=["pending"])
    assert pending.kind == "exact" and pending.save_path == "/data/library"

    done = await _approve_and_settle(linked, store)
    assert done.state == "seeding", done.error
    link = disk / "links" / "fr" / "Movie.2024.mkv"
    assert link.stat().st_ino == (disk / "library" / "Movie.2024" / "Movie.2024.mkv").stat().st_ino
    assert linked["qbit"].added[0]["savepath"] == "/data/links/fr"


async def test_a_data_entry_a_torrent_holds_is_not_a_source(linked, store: Store) -> None:
    await store.set_instance_ssh(
        linked["instance"],
        (await store.instance_ssh(linked["instance"])).model_copy(
            update={"data_roots": "/data/tv"}
        ),
    )
    sources = await plan_sources(store, CrossSeedFilters(data=True, torrents=False), 0)
    assert sources == [], "Show.S01 in /data/tv is the torrent's own content"


async def test_a_release_path_that_climbs_out_is_refused(linked, store: Store) -> None:
    """A .torrent is the tracker's, not ours: a path in it that leaves the
    link folder links nothing anywhere."""
    hostile = [("../../../escape.mkv", len(E1)), ("e2.mkv", len(E2)), ("x.srt", 120)]
    release = build_torrent("Show.S01", hostile, tracker="fr")
    linked["indexer"].releases = [("fr", "Show.S01 FR", release)]
    await _run(linked, store)
    done = await _approve_and_settle(linked, store)
    assert done.state == "failed" and "leaves" in done.error
    disk = linked["disk"]
    assert not (disk.parent / "escape.mkv").exists() and not (disk / "escape.mkv").exists()
    assert list((disk / "links").rglob("*.mkv")) == [], "what was linked before is removed"
    assert not linked["qbit"].added


async def test_ssh_over_http(store: Store, host) -> None:
    from datetime import datetime

    import httpx

    from tests.conftest import PASSWORD
    from tm import auth as tm_auth
    from tm.api import Deps, create_app
    from tm.config import Config
    from tm.sse import Hub

    cfg = Config()
    cfg.security.cookie_secure = False
    cfg.metrics.enabled = False
    manager = tm_auth.Manager(store, cfg.security)
    await manager.set_password("admin", PASSWORD)
    deps = Deps(
        store=store,
        auth=manager,
        hub=Hub(),
        clients=Pool(),
        config=cfg,
        version="test",
        started=datetime.now(),
    )
    transport = httpx.ASGITransport(app=create_app(deps))
    async with httpx.AsyncClient(transport=transport, base_url="http://tm.test") as api:
        await api.post("/api/v1/auth/login", json={"username": "admin", "password": PASSWORD})
        api.headers["X-CSRF-Token"] = api.cookies[tm_auth.CSRF_COOKIE]
        key = (await api.get("/api/v1/ssh/key")).json()["public_key"]
        assert key.startswith("ssh-ed25519 ") and key.endswith("torrent-manager")
        everything = (await api.get("/api/v1/ssh/key")).text + str(
            (await api.get(f"/api/v1/instances/{host['instance']}/ssh")).json()
        )
        assert "PRIVATE" not in everything
        bad = await api.put(
            f"/api/v1/instances/{host['instance']}/ssh", json={"host": "h", "user": "a b"}
        )
        assert bad.status_code == 422
        report = (await api.post(f"/api/v1/instances/{host['instance']}/ssh/test")).json()
        assert report["ok"] and report["host_key"].startswith("ssh-ed25519 ")
        overview = (await api.get("/api/v1/cross-seed")).json()
        assert overview["ssh_instances"] == [host["instance"]]


def test_asyncssh_is_not_loaded_until_a_host_is_used() -> None:
    """It would weigh on every `tm` process, for the few that need it."""
    code = "import sys, tm.cli.serve; sys.exit('asyncssh' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0
