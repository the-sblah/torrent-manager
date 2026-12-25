"""One instance's full torrent state, maintained by merging the partial
updates qBittorrent's sync endpoint returns.

Holding it here is what lets the store receive complete rows and never
read-modify-write.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

__all__ = ["FIELD_MAP", "Torrent", "View", "qbit_id"]


@dataclass(slots=True)
class Torrent:
    """The typed snapshot of one entry in the view."""

    hash: str = ""
    hash_v2: str = ""
    name: str = ""
    size: int = 0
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
    tracker_url: str = ""

    def api_value(self, api_field: str) -> tuple[Any, bool]:
        """The API-shaped value of one field, or ``(None, False)``."""
        attr = _API_ATTRS.get(api_field)
        if attr is None:
            return None, False
        return getattr(self, attr), True


#: Translates qBittorrent's field names to the API's, so an SSE delta can
#: carry only the fields that actually moved.
FIELD_MAP: dict[str, str] = {
    "name": "name",
    "size": "size",
    "total_size": "size",
    "progress": "progress",
    "state": "state",
    "dlspeed": "dl_speed",
    "upspeed": "up_speed",
    "downloaded": "downloaded",
    "uploaded": "uploaded",
    "ratio": "ratio",
    "eta": "eta",
    "added_on": "added_on",
    "completion_on": "completion_on",
    "seeding_time": "seeding_time",
    "category": "category",
    "tags": "tags",
    "save_path": "save_path",
}

_API_ATTRS: dict[str, str] = {
    "name": "name",
    "size": "size",
    "progress": "progress",
    "state": "state",
    "dl_speed": "dl_speed",
    "up_speed": "up_speed",
    "downloaded": "downloaded",
    "uploaded": "uploaded",
    "ratio": "ratio",
    "eta": "eta",
    "added_on": "added_on",
    "completion_on": "completion_on",
    "seeding_time": "seeding_time",
    "category": "category",
    "tags": "tags",
    "save_path": "save_path",
}


def _str(fields: dict[str, Any], key: str) -> str:
    value = fields.get(key)
    return value if isinstance(value, str) else ""


def _num(fields: dict[str, Any], key: str) -> int:
    value = fields.get(key)
    if isinstance(value, bool):
        return 0
    return int(value) if isinstance(value, int | float) else 0


def _float(fields: dict[str, Any], key: str) -> float:
    value = fields.get(key)
    if isinstance(value, bool):
        return 0.0
    return float(value) if isinstance(value, int | float) else 0.0


def _split_commas(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()] if value.strip() else []


def qbit_id(infohash: str, infohash_v2: str = "") -> str:
    """The id qBittorrent's per-torrent endpoints take for a torrent tm
    knows by its v1 infohash: the v2 infohash truncated to 40 characters
    when the torrent has one (hybrid or v2-only), else the v1 infohash."""
    return infohash_v2[:40] if infohash_v2 else infohash


def torrent_from(torrent_hash: str, fields: dict[str, Any]) -> Torrent:
    torrent = Torrent(
        hash=_str(fields, "infohash_v1") or _str(fields, "hash") or torrent_hash,
        hash_v2=_str(fields, "infohash_v2"),
        name=_str(fields, "name"),
        size=_num(fields, "size") or _num(fields, "total_size"),
        progress=_float(fields, "progress"),
        state=_str(fields, "state"),
        dl_speed=_num(fields, "dlspeed"),
        up_speed=_num(fields, "upspeed"),
        downloaded=_num(fields, "downloaded"),
        uploaded=_num(fields, "uploaded"),
        ratio=_float(fields, "ratio"),
        eta=_num(fields, "eta"),
        added_on=_num(fields, "added_on"),
        completion_on=_num(fields, "completion_on"),
        seeding_time=_num(fields, "seeding_time"),
        category=_str(fields, "category"),
        save_path=_str(fields, "save_path"),
        tracker_url=_str(fields, "tracker"),
    )
    torrent.tags = _split_commas(_str(fields, "tags"))
    return torrent


class View:
    """An instance's merged torrent state."""

    def __init__(self) -> None:
        self._raw: dict[str, dict[str, Any]] = {}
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
        self._raw = {}
        self._rid = 0

    def __len__(self) -> int:
        return len(self._raw)

    def apply(self, data: Any) -> tuple[dict[str, dict[str, Any]], list[str]]:
        """Merge a sync payload.

        Returns the raw changed fields per hash — so an SSE delta carries
        only what actually moved — and the v1 infohashes of the torrents that
        disappeared. qBittorrent keys a hybrid torrent by its truncated v2
        hash, but the store keys every torrent by v1, so a removal reported
        under the qBittorrent id would match no row.
        """
        if data.full_update:
            # A full update is authoritative: anything absent from it is gone.
            old = self._raw
            self._raw = {}
            changed: dict[str, dict[str, Any]] = {}
            for torrent_hash, fields in data.torrents.items():
                self._raw[torrent_hash] = dict(fields)
                changed[torrent_hash] = fields
            removed = [torrent_from(h, old[h]).hash for h in old if h not in self._raw]
            self._rid = data.rid
            return changed, self._gone(removed)

        changed = {}
        for torrent_hash, fields in data.torrents.items():
            current = self._raw.get(torrent_hash)
            is_new = current is None
            if current is None:
                current = {}
                self._raw[torrent_hash] = current
            delta: dict[str, Any] = {}
            for key, value in fields.items():
                if key in current and _same_scalar(current[key], value):
                    continue
                current[key] = value
                delta[key] = value
            if delta or is_new:
                changed[torrent_hash] = delta

        removed = []
        for torrent_hash in data.torrents_removed:
            if torrent_hash in self._raw:
                removed.append(torrent_from(torrent_hash, self._raw.pop(torrent_hash)).hash)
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
        fields = self._raw.get(torrent_hash)
        return torrent_from(torrent_hash, fields) if fields is not None else None

    def hashes(self) -> list[str]:
        return list(self._raw)

    def all(self) -> list[Torrent]:
        return [torrent_from(h, f) for h, f in self._raw.items()]


def _same_scalar(a: Any, b: Any) -> bool:
    """Compare two decoded JSON values cheaply.

    Anything that is not a scalar is treated as changed, which is safe: it
    only costs an extra field in a delta.
    """
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, int | float) and isinstance(b, int | float):
        return a == b
    if isinstance(a, str) and isinstance(b, str):
        return a == b
    return a is None and b is None
