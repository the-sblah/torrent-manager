"""The torrent query surface, shared by the API, the SSE subscription and
the CLI.

:meth:`Filter.where` builds SQL and :meth:`Filter.matches` evaluates the
same filter in memory. Those two must stay in agreement: the SSE hub uses
``matches`` to decide, per connection, whether a change is worth sending
without going back to the database for every subscriber on every delta. A
test pins them together, because a filter that means one thing in SQL and
another in memory produces live updates that disagree with the table under
them — and that looks like a rendering bug, not a filter bug.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field
from typing import Any

from tm.models import Torrent
from tm.store.base import StoreError, placeholders

__all__ = ["DEFAULT_LIMIT", "MAX_LIMIT", "SORT_COLUMNS", "Filter", "decode_cursor", "encode_cursor"]

DEFAULT_LIMIT = 200
MAX_LIMIT = 1000

#: Maps API sort names to columns. Anything not listed here is rejected
#: rather than interpolated, which is also what keeps this injection-free.
SORT_COLUMNS: dict[str, str] = {
    "name": "t.name",
    "size": "t.size",
    "progress": "t.progress",
    "state": "t.state_group",
    "dl_speed": "t.dl_speed",
    "up_speed": "t.up_speed",
    "downloaded": "t.downloaded",
    "uploaded": "t.uploaded",
    "ratio": "t.ratio",
    "eta": "t.eta_s",
    "added_on": "t.added_on",
    "completion": "t.completion_on",
    "seeding_time": "t.seeding_time_s",
    "category": "t.category",
    "save_path": "t.save_path",
    "risk": "t.risk",
    "instance": "i.name",
    "tracker": "k.slug",
}

#: Which torrent attribute a cursor must carry for a given sort. Kept beside
#: SORT_COLUMNS so the two cannot drift: a sort with no entry here would
#: page on the wrong value and silently skip or repeat rows.
_SORT_ATTRS: dict[str, str] = {
    "name": "name",
    "size": "size",
    "progress": "progress",
    "state": "state_group",
    "dl_speed": "dl_speed",
    "up_speed": "up_speed",
    "downloaded": "downloaded",
    "uploaded": "uploaded",
    "ratio": "ratio",
    "eta": "eta",
    "added_on": "added_on",
    "completion": "completion_on",
    "seeding_time": "seeding_time",
    "category": "category",
    "save_path": "save_path",
    "risk": "risk",
    "instance": "instance_name",
}


#: How long every announce of a torrent must fail before it is flagged. A
#: restarted qBittorrent takes a while to contact every tracker again.
ANNOUNCE_GRACE = 1800

#: A torrent no tracker knows is running. Both times are readings, so a
#: failure counts only once a later reading confirms it, however long tm
#: itself was down in between.
NOT_ANNOUNCED = (
    "(t.announce_failing_since > 0"
    f" AND t.trackers_at - t.announce_failing_since >= {ANNOUNCE_GRACE}"
    " AND t.unregistered = 0 AND t.stale = 0)"
)


@dataclass(slots=True)
class Filter:
    """A zero Filter matches everything."""

    query: str = ""
    instances: list[int] = field(default_factory=list)
    trackers: list[str] = field(default_factory=list)
    states: list[str] = field(default_factory=list)
    groups: list[str] = field(default_factory=list)
    categories: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)
    unregistered: bool | None = None
    cross_seed: bool | None = None
    stale: bool | None = None
    public_trackers: bool | None = None
    not_announced: bool | None = None
    #: Content carried by exactly one of your trackers.
    single_tracker: bool | None = None
    ratio_lt: float | None = None
    ratio_gt: float | None = None
    added_before: int | None = None
    added_after: int | None = None
    #: Scopes to one content group. It has deliberately no sort column:
    #: nobody sorts by an opaque digest, and not adding one keeps the
    #: parallel SORT_COLUMNS/_SORT_ATTRS maps out of this entirely.
    content_key: str = ""
    sort: str = ""
    limit: int = 0
    cursor: str = ""

    # ── SQL ──────────────────────────────────────────────────────────────

    def where(self) -> tuple[str, list[Any]]:
        """Build the shared predicate: SQL starting with ``WHERE``, or ``""``."""
        cond: list[str] = []
        args: list[Any] = []

        def add(sql: str, *values: Any) -> None:
            cond.append(sql)
            args.extend(values)

        def add_in(column: str, values: list[Any]) -> None:
            if values:
                add(f"{column} IN ({placeholders(len(values))})", *values)

        query = self.query.strip()
        if query:
            # FTS5 for multi-token queries; LIKE for short fragments, where
            # a prefix match is what the user actually means. A query
            # carrying FTS syntax characters also goes to LIKE rather than
            # being handed to the matcher as-is.
            if len(query) < 3 or any(char in query for char in '"*'):
                add("t.name LIKE ?", f"%{query}%")
            else:
                add(
                    "t.rowid IN (SELECT rowid FROM torrents_fts WHERE torrents_fts MATCH ?)",
                    fts_query(query),
                )

        add_in("t.instance_id", list(self.instances))
        add_in("k.slug", list(self.trackers))
        add_in("t.state", list(self.states))
        add_in("t.state_group", list(self.groups))
        add_in("t.category", list(self.categories))
        add_in("t.risk", list(self.risks))

        for tag in self.tags:
            # The tags column is a comma-joined string, so the delimiters
            # are added on both sides to stop "hd" matching "hdr".
            add("(','||t.tags||',') LIKE ?", f"%,{tag},%")

        if self.unregistered is not None:
            add("t.unregistered = ?", self.unregistered)
        if self.stale is not None:
            add("t.stale = ?", self.stale)
        if self.public_trackers is not None:
            add("t.public_trackers = ?", self.public_trackers)
        if self.not_announced is not None:
            add(f"{NOT_ANNOUNCED} = ?", self.not_announced)
        if self.single_tracker is not None:
            op = "IN" if self.single_tracker else "NOT IN"
            add(
                f"t.infohash {op} (SELECT ct1.infohash FROM torrent_content ct1 WHERE ct1.layout_key IN ("
                "SELECT ct2.layout_key FROM torrents t2 "
                "JOIN torrent_content ct2 ON ct2.infohash = t2.infohash "
                "WHERE ct2.layout_key <> '' AND t2.tracker_id IS NOT NULL "
                "GROUP BY ct2.layout_key HAVING COUNT(DISTINCT t2.tracker_id) = 1))"
            )
        if self.cross_seed is not None:
            op = "IN" if self.cross_seed else "NOT IN"
            add(
                f"t.infohash {op} "
                "(SELECT infohash FROM torrents GROUP BY infohash HAVING COUNT(*) > 1)"
            )
        if self.content_key:
            add("ct.layout_key = ?", self.content_key)
        if self.ratio_lt is not None:
            add("t.ratio < ?", self.ratio_lt)
        if self.ratio_gt is not None:
            add("t.ratio > ?", self.ratio_gt)
        if self.added_before is not None:
            add("t.added_on < ?", self.added_before)
        if self.added_after is not None:
            add("t.added_on > ?", self.added_after)

        if not cond:
            return "", []
        return " WHERE " + " AND ".join(cond), args

    def resolve_sort(self) -> tuple[str, bool, str]:
        """Return the column, whether it is descending, and the bare name."""
        sort = self.sort or "-added_on"
        desc = sort.startswith("-")
        if desc:
            sort = sort[1:]
        column = SORT_COLUMNS.get(sort)
        if column is None:
            raise StoreError(f"unknown sort field {sort!r}")
        return column, desc, sort

    def effective_limit(self) -> int:
        if self.limit <= 0:
            return DEFAULT_LIMIT
        return min(self.limit, MAX_LIMIT)

    # ── In-memory ────────────────────────────────────────────────────────

    def matches(self, t: Torrent) -> bool:
        """Evaluate the filter in memory.

        It is an approximation in exactly one place: the text query becomes
        a case-insensitive substring test rather than an FTS5 match. The
        cost of being wrong is a spurious row in a live update, which the
        client reconciles on its next full fetch.
        """
        query = self.query.strip()
        if query and query.lower() not in t.name.lower():
            return False
        if self.instances and t.instance not in self.instances:
            return False
        if self.trackers:
            slug = t.tracker.slug if t.tracker else ""
            if slug not in self.trackers:
                return False
        if self.states and t.state not in self.states:
            return False
        if self.groups and t.state_group not in self.groups:
            return False
        if self.categories and t.category not in self.categories:
            return False
        if self.risks and t.risk not in self.risks:
            return False
        for tag in self.tags:
            if tag not in t.tags:
                return False
        if self.unregistered is not None and self.unregistered != t.unregistered:
            return False
        if self.stale is not None and self.stale != t.stale:
            return False
        if self.public_trackers is not None and self.public_trackers != t.public_trackers:
            return False
        if self.not_announced is not None and self.not_announced != t.not_announced:
            return False
        # single_tracker depends on the other torrents of the content, which
        # a single row cannot tell; a live update may let a spurious row in
        # until the next full fetch, the same trade the text query makes.
        if self.cross_seed is not None and self.cross_seed != (t.cross_seed_count > 1):
            return False
        if self.content_key and self.content_key != t.content_key:
            return False
        if self.ratio_lt is not None and not t.ratio < self.ratio_lt:
            return False
        if self.ratio_gt is not None and not t.ratio > self.ratio_gt:
            return False
        if self.added_before is not None and not t.added_on < self.added_before:
            return False
        return not (self.added_after is not None and not t.added_on > self.added_after)

    def sort_value(self, t: Torrent) -> Any:
        """The value the cursor must carry for this filter's sort."""
        _, _, name = self.resolve_sort()
        if name == "tracker":
            return t.tracker.slug if t.tracker else ""
        return getattr(t, _SORT_ATTRS.get(name, "added_on"))


def fts_query(query: str) -> str:
    """Turn user input into a safe FTS5 prefix query.

    Each token is quoted, so punctuation in release names cannot become FTS
    syntax — an unquoted release name is full of characters FTS5 would read
    as operators, and the resulting error would surface as "search is
    broken".
    """
    out = []
    for token in query.split():
        cleaned = token.replace('"', "")
        if cleaned:
            out.append(f'"{cleaned}"*')
    if not out:
        return '""'
    return " AND ".join(out)


@dataclass(frozen=True, slots=True)
class Cursor:
    """A keyset position: the sort value, then the identity tiebreak."""

    value: Any
    instance: int
    hash: str


def encode_cursor(cursor: Cursor) -> str:
    # Compact separators, as Go's json.Marshal produces: the cursor is an
    # opaque token either way, but a shorter one keeps the URL shorter and
    # matches the Go build byte for byte.
    payload = json.dumps(
        {"v": cursor.value, "i": cursor.instance, "h": cursor.hash}, separators=(",", ":")
    )
    return base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")


def decode_cursor(text: str) -> Cursor:
    padding = "=" * (-len(text) % 4)
    try:
        raw = base64.urlsafe_b64decode(text + padding)
        data = json.loads(raw)
        return Cursor(value=data["v"], instance=int(data["i"]), hash=str(data["h"]))
    except Exception as err:
        raise StoreError(f"invalid cursor: {err}") from err
