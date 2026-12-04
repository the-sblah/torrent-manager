"""The media library on disk, matched to the torrents by inode.

The *arr import and cross-seed both hardlink, so a file of the library that
is still seeded shares its inode with a file of a torrent. Walking the live
torrents' content collects those inodes; walking the library then finds the
files no live torrent holds. Only ``stat`` is called: no file is opened.

A folder of the library is one item — a film, a season, an album — at a
depth set by the subcategory's kind. See docs/library.md.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from tm import logging as tm_logging
from tm.config import Disk
from tm.models import KIND_MUSIC, KIND_SERIES

__all__ = [
    "DiskItem",
    "DiskReport",
    "DiskScan",
    "Root",
    "live_inodes",
    "parse_pairs",
    "scan_root",
    "translate",
]

#: Let the first library sync land before the first scan.
STARTUP_DELAY = 120.0


@dataclass(frozen=True, slots=True)
class Root:
    path: str
    subcategory_id: int
    kind: str


@dataclass(slots=True)
class DiskItem:
    path: str
    subcategory_id: int
    name: str
    title_hint: str = ""
    size: int = 0
    file_count: int = 0
    unseeded_size: int = 0
    unseeded_files: int = 0


@dataclass(slots=True)
class DiskReport:
    items: list[DiskItem] = field(default_factory=list)
    torrents: int = 0
    # Live torrents whose content was not found where qBittorrent says it is.
    missing: int = 0


def parse_pairs(pairs: Iterable[str]) -> list[tuple[str, str]]:
    """``left=right`` entries, as the config writes them."""
    out: list[tuple[str, str]] = []
    for pair in pairs:
        left, sep, right = pair.partition("=")
        if not sep or not left.strip() or not right.strip():
            raise ValueError(f"expected left=right, got {pair!r}")
        out.append((left.strip(), right.strip()))
    return out


def translate(path: str, path_map: Sequence[tuple[str, str]]) -> str:
    """A path qBittorrent reports, as this process can read it. The longest
    matching prefix wins; a path matching none is returned unchanged."""
    best = ""
    target = ""
    for prefix, local in path_map:
        bare = prefix.rstrip("/")
        if (path == bare or path.startswith(bare + "/")) and len(bare) > len(best):
            best, target = bare, local.rstrip("/")
    return target + path[len(best) :] if best else path


def _walk_files(path: str) -> Iterable[os.stat_result]:
    if os.path.isfile(path):
        with contextlib.suppress(OSError):
            yield os.stat(path)
        return
    for dirpath, _, files in os.walk(path):
        for name in files:
            with contextlib.suppress(OSError):
                yield os.stat(os.path.join(dirpath, name))


def live_inodes(paths: Iterable[str]) -> tuple[set[tuple[int, int]], int, int]:
    """Every (device, inode) under these content paths, the number of paths
    walked, and how many of them did not exist."""
    inodes: set[tuple[int, int]] = set()
    walked = missing = 0
    for path in paths:
        walked += 1
        if not os.path.exists(path):
            missing += 1
            continue
        inodes.update((st.st_dev, st.st_ino) for st in _walk_files(path))
    return inodes, walked, missing


def _depth(kind: str) -> int:
    return 2 if kind in (KIND_SERIES, KIND_MUSIC) else 1


def _naming(parts: list[str], kind: str) -> tuple[str, str]:
    """A release name the parser understands, and a title hint."""
    if kind == KIND_SERIES:
        if len(parts) == 1:
            return parts[0], parts[0]
        return f"{parts[0]} - {parts[1]}", parts[0]
    if kind == KIND_MUSIC:
        return " - ".join(parts), ""
    return os.path.splitext(parts[0])[0] if len(parts) == 1 else parts[0], ""


def scan_root(
    root: Root, label: str, extensions: Iterable[str], live: set[tuple[int, int]]
) -> list[DiskItem]:
    """The items under one root. ``label`` prefixes their paths, so two
    roots never share one."""
    wanted = {e.lower() for e in extensions}
    depth = _depth(root.kind)
    items: dict[str, DiskItem] = {}
    for dirpath, dirs, files in os.walk(root.path):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        rel = os.path.relpath(dirpath, root.path)
        base = [] if rel == "." else rel.split(os.sep)
        for name in files:
            if os.path.splitext(name)[1].lower() not in wanted:
                continue
            try:
                st = os.stat(os.path.join(dirpath, name))
            except OSError:
                continue
            parts = [*base, name][:depth]
            key = "/".join([label, *parts])
            item = items.get(key)
            if item is None:
                title, hint = _naming(parts, root.kind)
                item = items[key] = DiskItem(
                    path=key, subcategory_id=root.subcategory_id, name=title, title_hint=hint
                )
            allocated = st.st_blocks * 512 if hasattr(st, "st_blocks") else st.st_size
            item.size += allocated
            item.file_count += 1
            if (st.st_dev, st.st_ino) not in live:
                item.unseeded_size += allocated
                item.unseeded_files += 1
    return sorted(items.values(), key=lambda i: i.path)


def scan(
    roots: Sequence[Root], content_paths: Sequence[str], extensions: Sequence[str]
) -> DiskReport:
    """The whole scan: blocking file-system work, run in a thread."""
    for root in roots:
        # An unmounted root would look like an empty library, and every
        # disk release would be dropped: refuse rather than guess.
        if not os.path.isdir(root.path):
            raise FileNotFoundError(f"library root {root.path} is missing or empty")
        with os.scandir(root.path) as entries:
            if not any(entries):
                raise FileNotFoundError(f"library root {root.path} is missing or empty")
    live, walked, missing = live_inodes(content_paths)
    report = DiskReport(torrents=walked, missing=missing)
    for root in roots:
        label = os.path.basename(root.path.rstrip("/")) or root.path
        report.items += scan_root(root, label, extensions, live)
    return report


class DiskScan:
    """A ``run`` loop plus a ``trigger``, like the other workers."""

    def __init__(self, store: object, cfg: Disk) -> None:
        self.store = store
        self.cfg = cfg
        self._log = tm_logging.get("disk")
        self._wake = asyncio.Event()

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.roots)

    def trigger(self) -> None:
        self._wake.set()

    async def roots(self) -> list[Root]:
        out: list[Root] = []
        for path, ref in parse_pairs(self.cfg.roots):
            category = await self.store.resolve_category(ref)  # type: ignore[attr-defined]
            if not category.parent:
                raise ValueError(f"{ref!r} is a top-level category; a root maps to a subcategory")
            out.append(Root(path=path, subcategory_id=category.id, kind=category.kind))
        return out

    async def once(self) -> DiskReport:
        store = self.store
        started = int(time.time())
        await store.disk_scan_started(started)  # type: ignore[attr-defined]
        try:
            roots = await self.roots()
            path_map = parse_pairs(self.cfg.path_map)
            paths = [
                translate(p, path_map)
                for p in await store.live_content_paths()  # type: ignore[attr-defined]
            ]
            report = await asyncio.to_thread(scan, roots, paths, list(self.cfg.extensions))
            await store.record_disk_scan(report)  # type: ignore[attr-defined]
        except Exception as err:
            await store.disk_scan_failed(str(err))  # type: ignore[attr-defined]
            raise
        unseeded = [i for i in report.items if i.unseeded_files]
        self._log.info(
            "disk scanned",
            items=len(report.items),
            unseeded=len(unseeded),
            unseeded_bytes=sum(i.unseeded_size for i in unseeded),
            torrents=report.torrents,
            missing=report.missing,
            seconds=int(time.time()) - started,
        )
        return report

    async def run(self) -> None:
        if not self.enabled:
            return
        wait = STARTUP_DELAY
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=wait)
            self._wake.clear()
            wait = self.cfg.interval.total_seconds()
            try:
                await self.once()
            except asyncio.CancelledError:
                raise
            except Exception as err:
                # Recorded on the scan row too, where Settings shows it.
                self._log.error("disk scan failed", error=str(err))
