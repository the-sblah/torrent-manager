"""Measure what a polling tm costs: the bytes it writes, table by table, its
processor time and its memory.

The real store, poller, risk pass and maintenance run against a synthetic
qBittorrent under a simulated clock, so an hour of polling takes well under
a minute::

    python -m tools.disk_writes --torrents 3000 --hours 1

SQLite writes twice: every changed page goes to the write-ahead log, then
the last version of each goes to the database at the next checkpoint. Both
are counted exactly, by reading the log after each commit, and each page is
named after the table or index it belongs to. ``--only`` runs a single
source of writes, which is how a cause is told from a suspicion. ``--page``
has a browser page open meanwhile.

To compare two versions, run this same file from a checkout of each.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import random
import resource
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, closing, contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import structlog

from tm import secret
from tm.config import Config
from tm.models import Instance, Policy, Tracker
from tm.poller import Maintenance, Poller, RiskRunner
from tm.poller import poller as poller_module
from tm.poller import risk as risk_module
from tm.qbit import Pool
from tm.sse import Hub
from tm.store import Filter, Store
from tm.store import base as store_base

POLL = 3
BUCKET = 300
#: A Monday, midnight UTC: the simulated days line up with real ones.
START = 1_767_571_200
WAL_HEADER, FRAME_HEADER = 32, 24
SOURCES = ("poll", "samples", "attribution", "hourly", "daily")
#: How often an open page asks for the totals, in seconds.
PAGE_REFRESH = 30
#: What a real instance sends as well, and tm has no use for.
UNUSED = (
    *("amount_left", "auto_tmm", "availability", "completed", "connections_count", "dl_limit"),
    *("downloaded_session", "f_l_piece_prio", "force_start", "last_activity", "max_ratio"),
    *("num_complete", "num_incomplete", "num_leechs", "num_seeds", "priority", "ratio_limit"),
    *("seeding_time_limit", "seen_complete", "super_seeding", "up_limit", "uploaded_session"),
)


class Clock:
    """The time every tm module under test reads."""

    def __init__(self) -> None:
        self.now = float(START)

    @contextmanager
    def installed(self) -> Iterator[None]:
        fake = SimpleNamespace(
            time=lambda: self.now, monotonic=lambda: self.now, perf_counter=time.perf_counter
        )
        modules: tuple[Any, ...] = (store_base, poller_module, risk_module)
        for module in modules:
            module.time = fake
        try:
            yield
        finally:
            for module in modules:
                module.time = time


class Stopwatch:
    """The processor time that this tool takes itself, left out of the figures."""

    spent = 0.0

    @contextmanager
    def running(self) -> Iterator[None]:
        started = time.thread_time()
        try:
            yield
        finally:
            self.spent += time.thread_time() - started


@dataclass
class Shape:
    """How much of the instance moves in :data:`POLL` seconds, as shares."""

    clock: float = 0.15  # reported with only its seeding time changed
    eta: float = 0.01  # and a new ETA
    speed: float = 0.005  # and a new speed
    traffic: float = 0.003  # and new upload and ratio
    state: float = 0.0002  # and another state
    downloading: int = 0  # torrents whose progress advances at every poll
    #: Speed, traffic and state only move in the few torrents that somebody
    #: downloads from; others take their place every hour. 0 means all.
    busy: int = 25


class FakeInstance:
    """A qBittorrent that answers sync requests with realistic deltas."""

    def __init__(
        self, torrents: int, shape: Shape, clock: Clock, seed: int = 1, interval: int = POLL
    ) -> None:
        self.rng = random.Random(seed)
        self.steps = interval / POLL
        self.shape, self.clock, self.rid = shape, clock, 0
        self.torrents: dict[str, dict[str, Any]] = {}
        for index in range(torrents):
            size = self.rng.randrange(10**8, 5 * 10**10)
            uploaded = self.rng.randrange(0, 3 * size)
            added = START - self.rng.randrange(3600, 400 * 86400)
            torrent_hash = f"{self.rng.getrandbits(160):040x}"
            name = f"Synthetic.Release.{index:05d}.1080p.WEB-DL.x264-GRP"
            self.torrents[torrent_hash] = {
                **dict.fromkeys(UNUSED, 1),
                "magnet_uri": f"magnet:?xt=urn:btih:{torrent_hash}&dn={name}&tr={'x' * 200}",
                "content_path": f"/data/library/{name}",
                "infohash_v1": torrent_hash,
                "name": name,
                "size": size,
                "progress": 1.0,
                "state": "stalledUP",
                "dlspeed": 0,
                "upspeed": 0,
                "downloaded": size,
                "uploaded": uploaded,
                "ratio": uploaded / size,
                "eta": 8640000,
                "added_on": added,
                "completion_on": added + 600,
                "seeding_time": int(clock.now) - added,
                "category": self.rng.choice(["films", "tv", "music"]),
                "tags": "",
                "save_path": "/data/library",
            }
        self.hashes = list(self.torrents)
        for torrent_hash in self.hashes[: shape.downloading]:
            self.torrents[torrent_hash].update(state="downloading", progress=0.0, completion_on=0)
        self._busy: tuple[int, list[str]] = (-1, [])

    def _some(self, share: float, among: list[str] | None = None) -> list[str]:
        """A random sample; a fraction of a torrent is a chance of one.
        The longer since the last poll, the more torrents moved at least once."""
        among = self.hashes if among is None else among
        exact = (1 - (1 - share) ** self.steps) * len(self.hashes)
        count = int(exact) + (self.rng.random() < exact % 1)
        return self.rng.sample(among, min(count, len(among)))

    def busy(self) -> list[str]:
        """The torrents somebody downloads from this hour."""
        hour = int(self.clock.now // 3600)
        if self._busy[0] != hour:
            count = self.shape.busy or len(self.hashes)
            self._busy = (hour, self.rng.sample(self.hashes, min(count, len(self.hashes))))
        return self._busy[1]

    def _delta(self) -> dict[str, dict[str, Any]]:
        delta: dict[str, dict[str, Any]] = {}

        def change(torrent_hash: str, **fields: Any) -> None:
            torrent = self.torrents[torrent_hash]
            age = int(self.clock.now) - torrent["added_on"]
            fields.update(
                seeding_time=age, time_active=age, reannounce=-age % 1800, popularity=1 / age
            )
            torrent.update(fields)
            delta.setdefault(torrent_hash, {}).update(fields)

        for h in self._some(self.shape.clock):
            change(h)
        for h in self._some(self.shape.eta):
            change(h, eta=self.rng.randrange(60, 8640000))
        for h in self._some(self.shape.speed, self.busy()):
            change(h, upspeed=self.rng.choice([0, self.rng.randrange(1000, 5_000_000)]))
        for h in self._some(self.shape.traffic, self.busy()):
            uploaded = self.torrents[h]["uploaded"] + self.rng.randrange(16_384, 10_000_000)
            change(h, uploaded=uploaded, ratio=uploaded / self.torrents[h]["size"])
        for h in self._some(self.shape.state, self.busy()):
            state = self.torrents[h]["state"]
            if state != "downloading":
                change(h, state="uploading" if state == "stalledUP" else "stalledUP")
        for h in self.hashes[: self.shape.downloading]:
            progress = (self.torrents[h]["progress"] + 0.0005 * self.steps) % 1.0
            change(h, progress=progress, downloaded=int(progress * self.torrents[h]["size"]))
        return delta

    def _announces(self, torrent_hash: str) -> list[dict[str, Any]]:
        url = f"https://tracker{int(torrent_hash[:2], 16) % 4}.example/announce"
        return [{"url": url, "status": 2, "tier": 0, "msg": ""}]

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v2/")
        if path == "sync/maindata":
            full = request.url.params.get("rid") == "0"
            self.rid += 1
            torrents = self.torrents if full else self._delta()
            body = {"rid": self.rid, "full_update": full, "torrents": torrents}
            return httpx.Response(200, json=body)
        if path == "torrents/info":
            listed = [{**t, "trackers": self._announces(h)} for h, t in self.torrents.items()]
            return httpx.Response(200, json=listed)
        if path == "torrents/trackers":
            return httpx.Response(200, json=self._announces(request.url.params["hash"]))
        return httpx.Response(200, text="2.11.2" if path == "app/webapiVersion" else "Ok.")


@dataclass
class WalMeter:
    """Counts the pages each commit appends to the log, and the pages each
    checkpoint copies from it into the database."""

    path: Path
    page_size: int = 4096
    log: Counter[tuple[str, int]] = field(default_factory=Counter)
    checkpointed: Counter[tuple[str, int]] = field(default_factory=Counter)
    source: str = ""
    _salt: bytes = b""
    _seen: int = 0
    #: page → the last source that wrote it, for this generation of the log.
    _pages: dict[int, str] = field(default_factory=dict)

    def scan(self) -> None:
        wal = Path(f"{self.path}-wal")
        if not wal.exists() or wal.stat().st_size < WAL_HEADER:
            return
        with wal.open("rb") as f:
            salt = f.read(WAL_HEADER)[16:24]
            if salt != self._salt:
                self.checkpoint()
                self._salt, self._seen = salt, 0
            step = FRAME_HEADER + self.page_size
            while True:
                f.seek(WAL_HEADER + self._seen * step)
                header = f.read(FRAME_HEADER)
                # Past the last commit the file still holds the frames of an
                # older generation, under another salt.
                if len(header) < FRAME_HEADER or header[8:16] != salt:
                    return
                page = struct.unpack(">I", header[:4])[0]
                self.log[self.source, page] += 1
                self._pages[page] = self.source
                self._seen += 1

    def checkpoint(self) -> None:
        for page, source in self._pages.items():
            self.checkpointed[source, page] += 1
        self._pages.clear()

    def bytes_by(self, key: Callable[[str, int], str]) -> dict[str, list[int]]:
        out: dict[str, list[int]] = {}
        for column, counts, size in (
            (0, self.log, self.page_size + FRAME_HEADER),
            (1, self.checkpointed, self.page_size),
        ):
            for (source, page), count in counts.items():
                out.setdefault(key(source, page), [0, 0])[column] += count * size
        return out


def meter_commits(store: Store, meter: WalMeter, own: Stopwatch) -> None:
    """Read the log after every commit, before the next one can reuse it."""
    plain = store.transaction

    @asynccontextmanager
    async def metered(*args: Any) -> AsyncIterator[Any]:
        async with plain(*args) as conn:
            yield conn
        with own.running():
            meter.scan()

    store.transaction = metered  # type: ignore[method-assign]


async def fill_history(store: Store, instance_id: int, days: int) -> None:
    """Give every torrent a sample per bucket for the days before START."""
    if not days:
        return
    async with store._conn() as conn:
        await conn.execute(
            """INSERT INTO torrent_samples
               WITH RECURSIVE b(bucket) AS (
                   SELECT ? UNION ALL SELECT bucket + ? FROM b WHERE bucket + ? < ?)
               SELECT t.instance_id, t.infohash, b.bucket, t.uploaded, t.downloaded, t.ratio, 0
               FROM (SELECT * FROM torrents WHERE instance_id = ? ORDER BY infohash) t
               CROSS JOIN b""",
            (START - days * 86400, BUCKET, BUCKET, START, instance_id),
        )
        await conn.execute(
            """INSERT INTO torrent_daily SELECT instance_id, infohash, (bucket/86400)*86400,
                      MAX(uploaded), MAX(downloaded) FROM torrent_samples GROUP BY 1, 2, 3"""
        )
        await conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def memory() -> float:
    """What this process holds in memory now, in MB: without the files it
    maps, where the system tells them apart."""
    status = Path("/proc/self/status")
    if status.exists():
        return int(status.read_text().split("RssAnon:")[1].split()[0]) / 1024
    out = subprocess.run(
        ["ps", "-o", "rss=", "-p", str(os.getpid())], capture_output=True, text=True, check=True
    )
    return int(out.stdout) / 1024


def peak_rss() -> float:
    unit = 1024 * 1024 if sys.platform == "darwin" else 1024
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / unit


@dataclass
class Result:
    meter: WalMeter
    names: dict[int, str]
    hours: float
    memory: list[float]
    processor: float

    @property
    def mb_per_hour(self) -> float:
        total = self.meter.bytes_by(lambda source, page: "all").get("all", [0, 0])
        return sum(total) / 1e6 / self.hours


async def simulate(args: argparse.Namespace, path: Path) -> Result:
    clock = Clock()
    with clock.installed():
        return await _simulate(args, path, clock)


async def _simulate(args: argparse.Namespace, path: Path, clock: Clock) -> Result:
    only = args.only or SOURCES
    shape = Shape(clock=args.clock_share, downloading=args.downloading, busy=args.busy)
    fake = FakeInstance(args.torrents, shape, clock, interval=args.interval)

    store = await Store.open(str(path), box=secret.Box(secret.generate_key()))
    instance = await store.create_instance(Instance(name="box", base_url="http://qb.test"))
    for index in range(4):
        slug = f"tracker{index}"
        tracker = await store.upsert_tracker(Tracker(slug=slug, name=slug))
        await store.add_tracker_host(tracker, f"{slug}.example")
        await store.set_policy(
            tracker, Policy(min_ratio=1.0, min_seed_time=10 * 86400, hnr_window=20 * 86400)
        )

    cfg = Config()
    own = Stopwatch()

    def answer(request: httpx.Request) -> httpx.Response:
        with own.running():
            return fake.handle(request)

    pool = Pool(transport=httpx.MockTransport(answer))
    # A page gets each delta before the next: the wait between two is real
    # time, and far shorter here.
    hub = Hub(coalesce=0.0005)
    poller = Poller(store, hub, pool, cfg.poll)
    risk, maintenance = RiskRunner(store, hub), Maintenance(store, cfg.database)
    worker = poller_module._Worker(poller, (await store.list_instances())[0])

    # Warm up: the first full update and every torrent's attribution are
    # paid once, not every hour, so they stay out of the figures.
    await worker.poll()
    if "attribution" in only:
        for _ in range(args.torrents // poller_module.ATTRIBUTION_BATCH + 1):
            client = await worker._client()
            await worker._refresh_attribution(client)
    await fill_history(store, instance.id, args.days)
    async with store._conn() as conn:
        await conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    meter = WalMeter(path)
    meter_commits(store, meter, own)

    def label(owner: Any, method: str, source: str) -> None:
        plain = getattr(owner, method, None)
        if plain is None:
            return

        async def labelled(*a: Any, **k: Any) -> Any:
            if source not in only:
                return None
            before, meter.source = meter.source, source
            try:
                return await plain(*a, **k)
            finally:
                meter.source = before

        setattr(owner, method, labelled)

    label(store, "upsert_torrents", "poll")
    label(store, "write_samples", "samples")
    label(worker, "_refresh_attribution", "attribution")
    label(risk, "once", "hourly")
    label(maintenance, "_rollup", "hourly")
    label(maintenance, "_prune", "daily")

    async def listen() -> None:
        async for _ in hub.stream(Filter()):
            pass

    page = asyncio.create_task(listen()) if args.page else None
    held = [memory()]
    persist = getattr(poller, "_persist_due", None)
    polls = int(args.hours * 3600 / args.interval)
    processor = 0.0
    for index in range(1, polls + 1):
        clock.now = START + index * args.interval
        elapsed = index * args.interval
        started = time.process_time() - own.spent
        await worker.poll()
        await worker._handle_success()
        if elapsed % 15 == 0 and persist is not None:
            meter.source = "poll"
            await persist()
        if page:
            await asyncio.sleep(0.002)
            if elapsed % PAGE_REFRESH < args.interval:
                await store.stats()
        processor += time.process_time() - own.spent - started
        if elapsed % 3600 < args.interval:
            await risk.once()
            await maintenance._rollup()
            held.append(memory())
        if elapsed % 86400 == 4 * 3600:
            await maintenance._prune()
    if page:
        page.cancel()
    meter.checkpoint()
    del store.transaction  # what closing writes is paid once, not every hour

    await store.close()
    await pool.aclose()
    names: dict[int, str] = {}
    # Not every SQLite is built with dbstat, which knows whose a page is.
    with closing(sqlite3.connect(path)) as conn, suppress(sqlite3.OperationalError):
        names = dict(conn.execute("SELECT pageno, name FROM dbstat").fetchall())
    return Result(meter, names, args.hours, held, processor / polls)


def report(result: Result) -> None:
    def table(title: str, rows: dict[str, list[int]]) -> None:
        print(f"\n{title:<34}{'log':>10}{'database':>10}{'total':>10}   MB/hour")
        for name, (log, database) in sorted(rows.items(), key=lambda r: -sum(r[1])):
            cells = [n / 1e6 / result.hours for n in (log, database, log + database)]
            print(f"  {name:<32}" + "".join(f"{c:>10.2f}" for c in cells))

    table("source", result.meter.bytes_by(lambda source, page: source or "other"))
    if result.names:
        names = result.names
        table(
            "table or index",
            result.meter.bytes_by(lambda source, page: names.get(page, "(free, pointer map)")),
        )
    print(f"\nwritten:   {result.mb_per_hour:.1f} MB/hour")
    print(f"processor: {result.processor * 1000:.1f} ms per poll")
    print(
        f"memory:    {result.memory[-1]:.0f} MB at the end,"
        f" {result.memory[0]:.0f} at the start, {peak_rss():.0f} peak"
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])  # type: ignore[union-attr]
    parser.add_argument("--torrents", type=int, default=3000)
    parser.add_argument("--interval", type=int, default=POLL, help="seconds between polls")
    parser.add_argument("--hours", type=float, default=1.0)
    parser.add_argument("--days", type=int, default=14, help="history filled in beforehand")
    parser.add_argument(
        "--clock-share", type=float, default=0.15, help="torrents in each delta (1 = all)"
    )
    parser.add_argument("--downloading", type=int, default=0)
    parser.add_argument("--busy", type=int, default=25, help="torrents with peers (0 = all)")
    parser.add_argument("--only", action="append", choices=SOURCES)
    parser.add_argument("--page", action="store_true", help="with a browser page open")
    return parser.parse_args(argv)


def main() -> None:
    args = parse_args()

    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.WARNING))
    folder = Path(tempfile.mkdtemp(prefix="tm-disk-writes-"))
    try:
        started = time.perf_counter()
        report(asyncio.run(simulate(args, folder / "tm.db")))
        print(f"({time.perf_counter() - started:.0f}s)")
    finally:
        shutil.rmtree(folder, ignore_errors=True)


if __name__ == "__main__":
    main()
