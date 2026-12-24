"""A fake qBittorrent, good enough to test the client against.

It emulates the behaviours that actually caused bugs against real
instances — the 204 login, the "Fails." body, session expiry, the 5.0
endpoint rename — rather than trying to be a complete server.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import httpx


@dataclass
class FakeQbit:
    """Records what it was asked and answers plausibly."""

    api_version: str = "2.11.2"
    app_version: str = "v5.0.0"
    #: "ok" answers 200 Ok., "bypass" answers 204 empty, "fail" answers
    #: 200 Fails., "ban" answers 403.
    login_mode: str = "ok"
    #: Fail the next N non-login requests with 403, as an expired session does.
    expire_next: int = 0
    torrents: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: Reported as removed on the next sync, then cleared.
    removed_next: list[str] = field(default_factory=list)
    export_data: bytes = b"d4:infod4:name1:aee"
    #: name → save path. setCategory to a name not here answers 409, as a
    #: real instance does; createCategory adds one.
    categories: dict[str, str] = field(default_factory=lambda: {"films": "/d/films"})
    #: Left out of the next categories listing only: a category created by
    #: someone else between a read and a write.
    hide_once: set[str] = field(default_factory=set)

    #: hash → announce URLs, in place of the single default tracker.
    announces: dict[str, list[str]] = field(default_factory=dict)
    #: Announces per torrent as (url, status, msg), listed in bulk. None
    #: plays an older qBittorrent, which ignores includeTrackers.
    statuses: dict[str, list[tuple[str, int, str]]] | None = None

    requests: list[httpx.Request] = field(default_factory=list)
    logins: int = 0

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    # ── Inspection helpers ───────────────────────────────────────────────

    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]

    def calls_to(self, suffix: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.endswith(suffix)]

    def last_form(self) -> dict[str, str]:
        return self._form(self.requests[-1])

    @staticmethod
    def _form(request: httpx.Request) -> dict[str, str]:
        body = request.content.decode()
        out: dict[str, str] = {}
        for pair in body.split("&"):
            if not pair:
                continue
            key, _, value = pair.partition("=")
            from urllib.parse import unquote_plus

            out[unquote_plus(key)] = unquote_plus(value)
        return out

    # ── The server ───────────────────────────────────────────────────────

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path.removeprefix("/api/v2/")

        if path == "auth/login":
            self.logins += 1
            if self.login_mode == "bypass":
                # A real instance answers 204 with no body when auth is
                # bypassed for the caller's subnet.
                return httpx.Response(204)
            if self.login_mode == "fail":
                return httpx.Response(200, text="Fails.")
            if self.login_mode == "ban":
                return httpx.Response(403, text="banned")
            return httpx.Response(200, text="Ok.")

        if self.expire_next > 0:
            self.expire_next -= 1
            return httpx.Response(403, text="Forbidden")

        if path == "app/webapiVersion":
            return httpx.Response(200, text=self.api_version)
        if path == "app/version":
            return httpx.Response(200, text=self.app_version)
        if path == "app/preferences":
            return httpx.Response(200, json={"save_path": "/downloads"})

        if path == "sync/maindata":
            removed, self.removed_next = self.removed_next, []
            return httpx.Response(
                200,
                json={
                    "rid": 7,
                    "full_update": request.url.params.get("rid") == "0",
                    "torrents": self.torrents,
                    "torrents_removed": removed,
                    "categories": {"films": {"name": "films", "savePath": "/d/films"}},
                    "tags": ["keep"],
                    "server_state": {"dl_info_speed": 10},
                },
            )
        if path == "torrents/info":
            wanted = request.url.params.get("hashes")
            chosen = set(wanted.split("|")) if wanted else set(self.torrents)
            entries = [
                {"hash": h, "auto_tmm": bool(t.get("auto_tmm"))}
                for h, t in self.torrents.items()
                if h in chosen
            ]
            if self.statuses is not None and request.url.params.get("includeTrackers") == "true":
                for entry in entries:
                    entry["infohash_v1"] = self.torrents[entry["hash"]].get("infohash_v1", "")
                    entry["trackers"] = [
                        {"url": url, "status": status, "tier": 0, "num_peers": 0, "msg": msg}
                        for url, status, msg in self.statuses.get(entry["hash"], [])
                    ]
            return httpx.Response(200, json=entries)
        if path == "torrents/categories":
            hidden, self.hide_once = self.hide_once, set()
            return httpx.Response(
                200,
                json={
                    n: {"name": n, "savePath": sp}
                    for n, sp in self.categories.items()
                    if n not in hidden
                },
            )
        if path == "torrents/createCategory":
            form = self._form(request)
            name = form.get("category", "")
            # qBittorrent refuses a name with a backslash, or a path-like one.
            invalid = not name or "\\" in name or name.startswith("/") or "//" in name
            if invalid or name in self.categories:
                return httpx.Response(409, text="Category name is invalid or already exists")
            self.categories[name] = form.get("savePath", "")
            return httpx.Response(200, text="")
        if path == "torrents/setCategory":
            name = self._form(request).get("category", "")
            if name and name not in self.categories:
                return httpx.Response(409, text="Category name does not exist")
            return httpx.Response(200, text="")
        if path == "torrents/tags":
            return httpx.Response(200, json=["keep", "hnr"])
        if path == "torrents/files":
            return httpx.Response(200, json=[{"name": "a.mkv", "size": 10}])
        if path == "sync/torrentPeers":
            return httpx.Response(200, json={"peers": {}})
        if path == "torrents/export":
            return httpx.Response(200, content=self.export_data)
        if path == "torrents/trackers":
            torrent_hash = request.url.params.get("hash")
            if torrent_hash in self.announces:
                return httpx.Response(
                    200,
                    json=[
                        {"url": url, "status": 2, "tier": 0, "num_peers": 0, "msg": ""}
                        for url in self.announces[torrent_hash]
                    ],
                )
            if torrent_hash not in self.torrents:
                return httpx.Response(404, text="Not Found")
            return httpx.Response(
                200,
                json=[
                    {"url": "** [DHT] **", "status": 0, "tier": 0, "num_peers": 0, "msg": ""},
                    {"url": "** [PeX] **", "status": 0, "tier": 0, "num_peers": 0, "msg": ""},
                    {"url": "** [LSD] **", "status": 0, "tier": 0, "num_peers": 0, "msg": ""},
                    {
                        "url": "https://tracker.example/abc/announce",
                        "status": 2,
                        "tier": 0,
                        "num_peers": 4,
                        "msg": "",
                    },
                ],
            )
        if path == "torrents/add":
            return httpx.Response(200, text="Ok.")

        # Every write endpoint answers a bare 200.
        if path.startswith("torrents/"):
            return httpx.Response(200, text="")

        return httpx.Response(404, text=json.dumps({"path": path}))
