"""One instance's full torrent state, maintained by merging the partial
updates qBittorrent's sync endpoint returns.

Holding it here is what lets the store receive complete rows and never
read-modify-write.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

__all__ = ["FIELD_MAP", "Torrent", "View", "qbit_id"]


@dataclass(slots=True)
class Torrent:
    """The typed state of one torrent, which the view updates in place."""

    hash: str = ""
    hash_v2: str = ""
    name: str = ""
    wanted_size: int = 0
    total_size: int = 0
    progress: float = 0.0
    state: str = ""
    dl_speed: int = 0
    up_speed: int = 0
    downloaded: int = 0
    uploaded: int = 0
    ratio: float = 0.0
    eta: int = 0
    added_on: int = 0
    completion_on: int = 0
    seeding_time: int = 0
    category: str = ""
    tags: list[str] = field(default_factory=list)
    save_path: str = ""

    @property
    def size(self) -> int:
        return self.wanted_size or self.total_size


def _str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _shared(value: Any) -> str:
    """A string that many torrents have in common, kept in memory once."""
    return sys.intern(_str(value))


def _tags(value: Any) -> list[str]:
    return [sys.intern(tag) for part in _str(value).split(",") if (tag := part.strip())]


def _num(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    return int(value) if isinstance(value, int | float) else 0


def _float(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    return float(value) if isinstance(value, int | float) else 0.0


#: qBittorrent's fields that tm keeps, as attributes of :class:`Torrent`, and
#: how to read each. It reports some fifty more for every torrent. They would
#: be most of the memory, and several move at every poll.
_READERS: dict[str, tuple[str, Callable[[Any], Any]]] = {
    "infohash_v2": ("hash_v2", _str),
    "name": ("name", _str),
    "size": ("wanted_size", _num),
    "total_size": ("total_size", _num),
    "progress": ("progress", _float),
    "state": ("state", _shared),
    "dlspeed": ("dl_speed", _num),
    "upspeed": ("up_speed", _num),
    "downloaded": ("downloaded", _num),
    "uploaded": ("uploaded", _num),
    "ratio": ("ratio", _float),
    "eta": ("eta", _num),
    "added_on": ("added_on", _num),
    "completion_on": ("completion_on", _num),
    "seeding_time": ("seeding_time", _num),
    "category": ("category", _shared),
    "tags": ("tags", _tags),
    "save_path": ("save_path", _shared),
}

#: The same, as the API names them: what an SSE delta can carry.
FIELD_MAP: dict[str, str] = {
    **{key: attribute for key, (attribute, _) in _READERS.items() if key != "infohash_v2"},
    "size": "size",
    "total_size": "size",
}


def qbit_id(infohash: str, infohash_v2: str = "") -> str:
    """The id qBittorrent's per-torrent endpoints take for a torrent tm
    knows by its v1 infohash: the v2 infohash truncated to 40 characters
    when the torrent has one (hybrid or v2-only), else the v1 infohash."""
    return infohash_v2[:40] if infohash_v2 else infohash


class View:
    """An instance's merged torrent state."""

    def __init__(self) -> None:
        self._torrents: dict[str, Torrent] = {}
        self._rid = 0

    @property
    def rid(self) -> int:
        """The request id to send on the next sync."""
        return self._rid

    def reset(self) -> None:
        """Forget everything, forcing a full resync.

        Used after a transport failure, where the instance's own delta
        buffer may have moved on while we were not listening.
        """
        self._torrents = {}
        self._rid = 0

    def __len__(self) -> int:
        return len(self._torrents)

    def apply(self, data: Any) -> tuple[dict[str, dict[str, Any]], list[str]]:
        """Merge a sync payload.

        Returns the raw changed fields per hash, of those tm keeps — so an SSE
        delta carries only what actually moved — and the v1 infohashes of the
        torrents that disappeared. qBittorrent keys a hybrid torrent by its
        truncated v2 hash, but the store keys every torrent by v1, so a removal
        reported under the qBittorrent id would match no row.
        """
        before = self._torrents
        if data.full_update:
            # A full update is authoritative: anything absent from it is gone.
            self._torrents = {}

        changed: dict[str, dict[str, Any]] = {}
        for torrent_hash, fields in data.torrents.items():
            torrent = self._torrents.get(torrent_hash)
            is_new = torrent is None
            if torrent is None:
                torrent = Torrent(hash=_str(fields.get("hash")) or torrent_hash)
                self._torrents[torrent_hash] = torrent
            delta: dict[str, Any] = {}
            v1 = _str(fields.get("infohash_v1"))
            if v1 and v1 != torrent.hash:
                torrent.hash = delta["infohash_v1"] = v1
            for key, raw in fields.items():
                if key not in _READERS:
                    continue
                attribute, read = _READERS[key]
                value = read(raw)
                if is_new or getattr(torrent, attribute) != value:
                    setattr(torrent, attribute, value)
                    delta[key] = raw
            if delta or is_new:
                changed[torrent_hash] = delta

        if data.full_update:
            removed = [t.hash for h, t in before.items() if h not in self._torrents]
        else:
            gone = (self._torrents.pop(h, None) for h in data.torrents_removed)
            removed = [t.hash for t in gone if t is not None]
        self._rid = data.rid
        return changed, self._gone(removed)

    def _gone(self, removed: list[str]) -> list[str]:
        """Those that no torrent has any more. One whose id changes, as when a
        magnet turns out to be hybrid, keeps its v1 hash."""
        if not removed:
            return removed
        present = {t.hash for t in self.all()}
        return [h for h in removed if h not in present]

    def torrent(self, torrent_hash: str) -> Torrent | None:
        return self._torrents.get(torrent_hash)

    def hashes(self) -> list[str]:
        return list(self._torrents)

    def all(self) -> list[Torrent]:
        return list(self._torrents.values())
