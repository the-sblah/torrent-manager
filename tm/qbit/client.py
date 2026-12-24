"""A client for the qBittorrent Web API v2.

It knows nothing about the store or the config file: it takes connection
details and returns typed results.

Two quirks of the real server drive most of the odd-looking code here, and
both were found the hard way against live instances:

* **Any 2xx is success.** qBittorrent answers ``204 No Content`` to
  ``/auth/login`` when authentication is bypassed for the caller's subnet,
  which is the default on many seedboxes and on localhost. Treating only
  200-with-``Ok.`` as success makes those instances unusable.
* **The endpoints were renamed in 5.0.** ``pause``/``resume`` became
  ``stop``/``start`` in Web API 2.11. The version is probed, never assumed,
  and the probe logs in first — choosing the name lazily inside the request
  path made the first call after startup always pick the older one.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

import httpx

from tm import logging as tm_logging

__all__ = [
    "AddOptions",
    "BannedError",
    "Client",
    "Config",
    "ForbiddenError",
    "Limits",
    "MainData",
    "NamedFile",
    "QbitError",
    "Tracker",
    "UnauthorisedError",
    "compare_versions",
]

#: Response bodies are bounded; an instance returning something enormous is
#: a bug, not a payload worth buffering.
MAX_BODY = 64 << 20


class QbitError(Exception):
    """Any failure talking to an instance."""


class UnauthorisedError(QbitError):
    """The credentials were rejected.

    Distinct from a transport failure, because the remedy is different: fix
    the password, not wait for the network.
    """


class ForbiddenError(QbitError):
    """The session expired mid-request.

    The client re-authenticates and retries once on its own.
    """


class BannedError(QbitError):
    """qBittorrent's IP ban after repeated failed logins."""


@dataclass(frozen=True, slots=True)
class Config:
    """Describes one instance."""

    base_url: str
    username: str = ""
    password: str = ""
    tls_skip_verify: bool = False
    timeout: float = 20.0


@dataclass(slots=True)
class Tracker:
    """One announce entry as qBittorrent reports it."""

    url: str = ""
    status: int = 0
    tier: int = 0
    num_peers: int = 0
    msg: str = ""


def _announces(entries: list[dict[str, Any]]) -> list[Tracker]:
    out = []
    for entry in entries:
        url = str(entry.get("url", ""))
        if url.strip().startswith("**"):
            continue
        out.append(
            Tracker(
                url=url,
                status=int(entry.get("status") or 0),
                tier=int(entry.get("tier") or 0),
                num_peers=int(entry.get("num_peers") or 0),
                msg=str(entry.get("msg") or ""),
            )
        )
    return out


@dataclass(slots=True)
class MainData:
    """qBittorrent's incremental sync payload.

    Torrent entries are *partial* on an update: only changed fields are
    present, which is why they stay as plain dicts until the poller merges
    them into its view.
    """

    rid: int = 0
    full_update: bool = False
    torrents: dict[str, dict[str, Any]] = field(default_factory=dict)
    torrents_removed: list[str] = field(default_factory=list)
    categories: dict[str, str] = field(default_factory=dict)
    categories_removed: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    tags_removed: list[str] = field(default_factory=list)
    server_state: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class Limits:
    """Per-torrent caps. A ``None`` field is left unchanged."""

    upload_bytes: int | None = None
    download_bytes: int | None = None
    ratio: float | None = None
    seeding_time: int | None = None  # minutes, as qBittorrent counts it


@dataclass(slots=True)
class NamedFile:
    """One uploaded .torrent."""

    name: str
    data: bytes


@dataclass(slots=True)
class AddOptions:
    """Configures an add. Files and URLs may be combined."""

    files: list[NamedFile] = field(default_factory=list)
    urls: list[str] = field(default_factory=list)
    save_path: str = ""
    category: str = ""
    tags: list[str] = field(default_factory=list)
    # True adds it stopped, False started; None leaves it to the instance's
    # own "do not start the download automatically".
    paused: bool | None = None
    skip_checking: bool = False
    sequential_dl: bool = False
    first_last_piece: bool = False
    rename: str = ""
    limits: Limits = field(default_factory=Limits)
    auto_tmm: bool | None = None
    #: Original, Subfolder or NoSubfolder; empty leaves it to the
    #: instance's preference. A cross-seed sends Original, so the data it
    #: points at is where the .torrent says, whatever the preference.
    content_layout: str = ""


def compare_versions(a: str, b: str) -> int:
    """Compare dotted numeric versions.

    Unparsable parts sort as zero, and a missing version compares as older
    than everything — which is the safe direction: an unprobed instance
    gets the pre-5.0 endpoint names, and those fail loudly rather than
    silently doing the wrong thing.
    """

    def parts(text: str) -> list[int]:
        out = []
        for chunk in text.split("."):
            digits = chunk.lstrip("v")
            number = ""
            for char in digits:
                if not char.isdigit():
                    break
                number += char
            out.append(int(number) if number else 0)
        return out

    left, right = parts(a), parts(b)
    for index in range(max(len(left), len(right))):
        x = left[index] if index < len(left) else 0
        y = right[index] if index < len(right) else 0
        if x != y:
            return -1 if x < y else 1
    return 0


def _hash_list(hashes: list[str]) -> str:
    """qBittorrent's pipe-separated hash parameter, which is what lets one
    call act on a whole batch."""
    return "|".join(hashes)


class Client:
    """Talks to one qBittorrent instance.

    Safe for concurrent use: the login lock serialises re-authentication so
    a burst of 403s produces one login, not ten.
    """

    def __init__(self, cfg: Config, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        base = cfg.base_url.strip().rstrip("/")
        if not base:
            raise QbitError("qbit: base URL is empty")
        self.cfg = Config(
            base_url=base,
            username=cfg.username,
            password=cfg.password,
            tls_skip_verify=cfg.tls_skip_verify,
            timeout=cfg.timeout if cfg.timeout > 0 else 20.0,
        )
        self._log = tm_logging.get("qbit")
        self._lock = asyncio.Lock()
        self._logged_in = False
        self._api_version = ""
        self._app_version = ""
        # The cookie jar holds the SID cookie qBittorrent issues on login.
        self._http = httpx.AsyncClient(
            timeout=self.cfg.timeout,
            verify=not self.cfg.tls_skip_verify,
            follow_redirects=False,
            limits=httpx.Limits(max_keepalive_connections=4, keepalive_expiry=90.0),
            # Tests inject a transport that emulates qBittorrent; nothing
            # else passes this.
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> Client:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    @property
    def versions(self) -> tuple[str, str]:
        """The probed Web API and application versions, cached from login."""
        return self._api_version, self._app_version

    # ── Transport ────────────────────────────────────────────────────────

    def _url(self, path: str) -> str:
        return f"{self.cfg.base_url}/api/v2/{path}"

    async def _send(self, request: httpx.Request) -> bytes:
        try:
            response = await self._http.send(request)
        except httpx.HTTPError as err:
            raise QbitError(f"qbit: {request.method} {request.url.path}: {err}") from err

        body = response.content[:MAX_BODY]

        # Any 2xx is success. qBittorrent answers 200 with a short body for
        # most calls, but returns 204 No Content for some — notably
        # /auth/login when authentication is bypassed for the caller's
        # subnet, which is a common seedbox and localhost setup.
        if 200 <= response.status_code < 300:
            return body
        if response.status_code == 403:
            raise ForbiddenError("qbit: session expired")
        if response.status_code == 401:
            raise UnauthorisedError("qbit: credentials rejected")
        message = body.decode("utf-8", "replace").strip()[:200]
        raise QbitError(
            f"qbit: {request.method} {request.url.path}: "
            f"{response.status_code} {response.reason_phrase}: {message}"
        )

    def _build(self, method: str, path: str, form: dict[str, str] | None = None) -> httpx.Request:
        url = self._url(path)
        headers = {
            # qBittorrent rejects cross-origin-looking requests without a
            # Referer matching its own address.
            "Referer": self.cfg.base_url,
        }
        if method == "GET":
            return self._http.build_request("GET", url, params=form or None, headers=headers)
        return self._http.build_request("POST", url, data=form or {}, headers=headers)

    async def _do(self, method: str, path: str, form: dict[str, str] | None = None) -> bytes:
        """Perform a request, logging in first if needed and retrying once
        on a 403 (the session expired between calls)."""
        await self._ensure_login()
        try:
            return await self._send(self._build(method, path, form))
        except ForbiddenError:
            self._logged_in = False
            await self._ensure_login()
            return await self._send(self._build(method, path, form))

    async def _ensure_login(self) -> None:
        async with self._lock:
            if self._logged_in:
                return
            await self._login_locked()

    async def _login_locked(self) -> None:
        request = self._build(
            "POST",
            "auth/login",
            {"username": self.cfg.username, "password": self.cfg.password},
        )
        try:
            body = await self._send(request)
        except ForbiddenError as err:
            raise BannedError("qbit: client banned by too many failed logins") from err

        # qBittorrent says "Ok." on success and "Fails." on bad credentials,
        # but returns an empty 204 when it is configured to bypass
        # authentication for this client. Only an explicit rejection is a
        # failure; anything else that reached 2xx counts as a live session.
        if body.decode("utf-8", "replace").strip().lower() == "fails.":
            raise UnauthorisedError("qbit: credentials rejected")
        self._logged_in = True

        # Probe versions while the lock is held: the API version selects
        # endpoint names for every later call.
        for path, attr in (("app/webapiVersion", "_api_version"), ("app/version", "_app_version")):
            try:
                value = await self._send(self._build("GET", path))
            except QbitError:
                continue
            setattr(self, attr, value.decode("utf-8", "replace").strip())

    async def login(self) -> None:
        """Authenticate eagerly, which is what the connectivity test wants."""
        await self._ensure_login()

    # ── Version-dependent endpoint naming ────────────────────────────────

    async def _uses_stop_start(self) -> bool:
        """Whether this instance speaks the qBittorrent 5.0 endpoint names.

        ``/torrents/pause`` and ``/torrents/resume`` were renamed to
        ``/torrents/stop`` and ``/torrents/start`` in Web API 2.11. This is
        the single most likely source of "works on my seedbox, not yours",
        so it is probed rather than assumed.

        It logs in first when the version is not yet known: the endpoint
        name is chosen before the request is built, so probing lazily
        inside the request path would make the first call after startup
        always pick the older name.
        """
        if not self._api_version:
            # A login failure is not reported here: the request that follows
            # makes the same call and surfaces the real error.
            with suppress(QbitError):
                await self._ensure_login()
        return compare_versions(self._api_version, "2.11") >= 0

    # ── Reads ────────────────────────────────────────────────────────────

    def _json(self, body: bytes, what: str) -> Any:
        try:
            return json.loads(body)
        except ValueError as err:
            raise QbitError(f"qbit: decoding {what}: {err}") from err

    async def sync_main_data(self, rid: int = 0) -> MainData:
        """Fetch changes since *rid*.

        Passing 0 asks for a full snapshot; the reply says which it gave via
        ``full_update``.
        """
        raw = self._json(await self._do("GET", "sync/maindata", {"rid": str(rid)}), "maindata")
        if not isinstance(raw, dict):
            raise QbitError("qbit: decoding maindata: expected an object")

        categories = {}
        for name, entry in (raw.get("categories") or {}).items():
            categories[name] = (entry or {}).get("savePath", "")

        return MainData(
            rid=int(raw.get("rid") or 0),
            full_update=bool(raw.get("full_update")),
            torrents=raw.get("torrents") or {},
            torrents_removed=raw.get("torrents_removed") or [],
            categories=categories,
            categories_removed=raw.get("categories_removed") or [],
            tags=raw.get("tags") or [],
            tags_removed=raw.get("tags_removed") or [],
            server_state=raw.get("server_state") or {},
        )

    async def torrent_count(self) -> int:
        """How many torrents the instance holds.

        Used by the connectivity test to prove the credentials actually
        work for reads, not just for login.
        """
        raw = self._json(await self._do("GET", "torrents/info"), "torrent list")
        if not isinstance(raw, list):
            raise QbitError("qbit: decoding torrent list: expected an array")
        return len(raw)

    async def trackers(self, torrent_hash: str) -> list[Tracker]:
        """A torrent's announce list.

        qBittorrent includes three pseudo-entries (DHT, PeX, LSD) which are
        filtered out here: they are not trackers and would pollute
        attribution.
        """
        raw = self._json(
            await self._do("GET", "torrents/trackers", {"hash": torrent_hash}), "trackers"
        )
        if not isinstance(raw, list):
            raise QbitError("qbit: decoding trackers: expected an array")

        return _announces(raw)

    async def all_trackers(self) -> dict[str, list[Tracker]] | None:
        """Every torrent's announce list in one request, by v1 infohash.

        None when this qBittorrent does not know ``includeTrackers``: it
        ignores the parameter and lists the torrents without them.
        """
        raw = self._json(
            await self._do("GET", "torrents/info", {"includeTrackers": "true"}), "torrent list"
        )
        if not isinstance(raw, list):
            raise QbitError("qbit: decoding torrent list: expected an array")
        out: dict[str, list[Tracker]] = {}
        for entry in raw:
            if "trackers" not in entry:
                return None
            torrent_hash = str(entry.get("infohash_v1") or entry.get("hash") or "")
            out[torrent_hash] = _announces(entry["trackers"] or [])
        return out

    async def preferences(self) -> dict[str, Any]:
        """The instance's settings, of which the UI uses the default save path."""
        raw = self._json(await self._do("GET", "app/preferences"), "preferences")
        if not isinstance(raw, dict):
            raise QbitError("qbit: decoding preferences: expected an object")
        return raw

    async def categories(self) -> dict[str, str]:
        """The instance's categories and their save paths."""
        raw = self._json(await self._do("GET", "torrents/categories"), "categories")
        if not isinstance(raw, dict):
            raise QbitError("qbit: decoding categories: expected an object")
        return {name: (entry or {}).get("savePath", "") for name, entry in raw.items()}

    async def tags(self) -> list[str]:
        """The instance's tags."""
        raw = self._json(await self._do("GET", "torrents/tags"), "tags")
        if not isinstance(raw, list):
            raise QbitError("qbit: decoding tags: expected an array")
        return [str(tag) for tag in raw]

    async def peers(self, torrent_hash: str) -> dict[str, Any]:
        """A torrent's peer list, passed straight through; never cached."""
        raw = self._json(
            await self._do("GET", "sync/torrentPeers", {"hash": torrent_hash, "rid": "0"}), "peers"
        )
        if not isinstance(raw, dict):
            raise QbitError("qbit: decoding peers: expected an object")
        return raw

    async def files(self, torrent_hash: str) -> list[dict[str, Any]]:
        """A torrent's file list."""
        raw = self._json(await self._do("GET", "torrents/files", {"hash": torrent_hash}), "files")
        if not isinstance(raw, list):
            raise QbitError("qbit: decoding files: expected an array")
        return raw

    async def info(self, hashes: list[str]) -> list[dict[str, Any]]:
        """These torrents as the instance has them now: state, progress,
        save path. One missing from the answer is not on the instance."""
        raw = self._json(
            await self._do("GET", "torrents/info", {"hashes": _hash_list(hashes)}), "torrents"
        )
        if not isinstance(raw, list):
            raise QbitError("qbit: decoding torrents: expected an array")
        return raw

    async def export(self, torrent_hash: str) -> bytes:
        """The .torrent bytes for a torrent already on the instance.

        This is what makes cross-seeding to a second instance possible
        without going back to the tracker for the file, and what the
        content scan digests for piece-level identity.
        """
        body = await self._do("GET", "torrents/export", {"hash": torrent_hash})
        if not body:
            raise QbitError(f"qbit: export of {torrent_hash} returned no data")
        return body

    # ── Writes ───────────────────────────────────────────────────────────

    async def _post(self, path: str, form: dict[str, str]) -> None:
        await self._do("POST", path, form)

    async def start(self, hashes: list[str]) -> None:
        """Resume torrents, using the endpoint name this instance speaks."""
        path = "torrents/start" if await self._uses_stop_start() else "torrents/resume"
        await self._post(path, {"hashes": _hash_list(hashes)})

    async def stop(self, hashes: list[str]) -> None:
        """Pause torrents."""
        path = "torrents/stop" if await self._uses_stop_start() else "torrents/pause"
        await self._post(path, {"hashes": _hash_list(hashes)})

    async def recheck(self, hashes: list[str]) -> None:
        """Re-verify torrent data against its pieces."""
        await self._post("torrents/recheck", {"hashes": _hash_list(hashes)})

    async def rename_file(self, torrent_hash: str, old_path: str, new_path: str) -> None:
        """Point one of a torrent's files at another path under its save
        path; a stopped torrent whose file is not there yet only changes
        where it will look."""
        await self._post(
            "torrents/renameFile",
            {"hash": torrent_hash, "oldPath": old_path, "newPath": new_path},
        )

    async def rename_folder(self, torrent_hash: str, old_path: str, new_path: str) -> None:
        await self._post(
            "torrents/renameFolder",
            {"hash": torrent_hash, "oldPath": old_path, "newPath": new_path},
        )

    async def remove_trackers(self, torrent_hash: str, urls: list[str]) -> None:
        """Drop announce URLs from one torrent."""
        await self._post("torrents/removeTrackers", {"hash": torrent_hash, "urls": "|".join(urls)})

    async def reannounce(self, hashes: list[str]) -> None:
        """Force an announce to the trackers."""
        await self._post("torrents/reannounce", {"hashes": _hash_list(hashes)})

    async def set_force_start(self, hashes: list[str], enabled: bool) -> None:
        """Toggle ignoring queue limits."""
        await self._post(
            "torrents/setForceStart",
            {"hashes": _hash_list(hashes), "value": "true" if enabled else "false"},
        )

    async def set_auto_management(self, hashes: list[str], enabled: bool) -> None:
        """Toggle qBittorrent's automatic torrent management."""
        await self._post(
            "torrents/setAutoManagement",
            {"hashes": _hash_list(hashes), "enable": "true" if enabled else "false"},
        )

    async def set_category(self, hashes: list[str], category: str) -> None:
        """Assign a category. An empty string clears it."""
        await self._post(
            "torrents/setCategory", {"hashes": _hash_list(hashes), "category": category}
        )

    async def auto_managed(self, hashes: list[str]) -> set[str]:
        """The hashes, of these, under automatic torrent management — for
        which a category change is also a move of the files."""
        raw = self._json(
            await self._do("GET", "torrents/info", {"hashes": _hash_list(hashes)}), "torrent list"
        )
        if not isinstance(raw, list):
            raise QbitError("qbit: decoding torrent list: expected an array")
        return {
            str(t.get("hash", "")).lower() for t in raw if isinstance(t, dict) and t.get("auto_tmm")
        }

    async def create_category(self, name: str, save_path: str = "") -> None:
        await self._post("torrents/createCategory", {"category": name, "savePath": save_path})

    async def ensure_category(self, name: str) -> None:
        """Create a category if this instance does not have it.

        setCategory refuses a name the instance does not know (409), and a
        category name mapped in tm is not necessarily one every instance has
        been given. An empty save path leaves the instance's default rule in
        charge, which is what it would do for a category made by hand.
        """
        if not name or name in await self.categories():
            return
        try:
            await self.create_category(name)
        except QbitError:
            # Another writer may have created it between the read and the
            # create; only a category that still does not exist is a failure.
            if name not in await self.categories():
                raise

    async def add_tags(self, hashes: list[str], tags: list[str]) -> None:
        await self._post("torrents/addTags", {"hashes": _hash_list(hashes), "tags": ",".join(tags)})

    async def remove_tags(self, hashes: list[str], tags: list[str]) -> None:
        await self._post(
            "torrents/removeTags", {"hashes": _hash_list(hashes), "tags": ",".join(tags)}
        )

    async def set_location(self, hashes: list[str], location: str) -> None:
        """Move torrent data to a new path."""
        await self._post(
            "torrents/setLocation", {"hashes": _hash_list(hashes), "location": location}
        )

    async def set_limits(self, hashes: list[str], limits: Limits) -> None:
        """Apply whichever limits are set, in as few calls as possible."""
        joined = _hash_list(hashes)
        if limits.upload_bytes is not None:
            await self._post(
                "torrents/setUploadLimit", {"hashes": joined, "limit": str(limits.upload_bytes)}
            )
        if limits.download_bytes is not None:
            await self._post(
                "torrents/setDownloadLimit", {"hashes": joined, "limit": str(limits.download_bytes)}
            )
        if limits.ratio is not None or limits.seeding_time is not None:
            # -2 means "use the global limit".
            ratio = _float(limits.ratio) if limits.ratio is not None else "-2"
            seeding = str(limits.seeding_time) if limits.seeding_time is not None else "-2"
            await self._post(
                "torrents/setShareLimits",
                {
                    "hashes": joined,
                    "ratioLimit": ratio,
                    "seedingTimeLimit": seeding,
                    "inactiveSeedingTimeLimit": "-2",
                },
            )

    async def delete(self, hashes: list[str], delete_files: bool) -> None:
        """Remove torrents, optionally erasing their data."""
        await self._post(
            "torrents/delete",
            {"hashes": _hash_list(hashes), "deleteFiles": "true" if delete_files else "false"},
        )

    async def add(self, opt: AddOptions) -> None:
        """Upload torrents.

        Sending it as multipart is what lets files and options travel in one
        request.
        """
        if not opt.files and not opt.urls:
            raise QbitError("qbit: nothing to add")
        await self._ensure_login()

        fields: dict[str, str] = {}
        if opt.urls:
            fields["urls"] = "\n".join(opt.urls)
        if opt.save_path:
            fields["savepath"] = opt.save_path
        if opt.category:
            fields["category"] = opt.category
        if opt.tags:
            fields["tags"] = ",".join(opt.tags)
        if opt.paused is not None:
            # Sent either way: left out, the instance's preference decides,
            # and an unchecked "add stopped" would still add it stopped.
            # Renamed alongside pause/resume in 5.0.
            fields["stopped" if await self._uses_stop_start() else "paused"] = (
                "true" if opt.paused else "false"
            )
        if opt.skip_checking:
            fields["skip_checking"] = "true"
        if opt.sequential_dl:
            fields["sequentialDownload"] = "true"
        if opt.first_last_piece:
            fields["firstLastPiecePrio"] = "true"
        if opt.rename:
            fields["rename"] = opt.rename
        if opt.auto_tmm is not None:
            fields["autoTMM"] = "true" if opt.auto_tmm else "false"
        if opt.content_layout:
            fields["contentLayout"] = opt.content_layout
        if opt.limits.upload_bytes is not None:
            fields["upLimit"] = str(opt.limits.upload_bytes)
        if opt.limits.download_bytes is not None:
            fields["dlLimit"] = str(opt.limits.download_bytes)
        if opt.limits.ratio is not None:
            fields["ratioLimit"] = _float(opt.limits.ratio)
        if opt.limits.seeding_time is not None:
            fields["seedingTimeLimit"] = str(opt.limits.seeding_time)

        files = [("torrents", (f.name, f.data, "application/x-bittorrent")) for f in opt.files]
        request = self._http.build_request(
            "POST",
            self._url("torrents/add"),
            data=fields,
            files=files or None,
            headers={"Referer": self.cfg.base_url},
        )
        try:
            body = await self._send(request)
        except ForbiddenError as err:
            self._logged_in = False
            raise QbitError(f"qbit: add rejected after session expiry: {err}") from err

        # qBittorrent answers "Fails." with HTTP 200 when it rejects every
        # torrent in the request.
        if body.decode("utf-8", "replace").strip() == "Fails.":
            raise QbitError(
                "qbit: instance rejected the torrent (already present, or not a valid torrent)"
            )


def _float(value: float) -> str:
    """Render a float the way Go's strconv.FormatFloat(-1) did: shortest
    representation that round-trips, and no trailing ".0"."""
    text = repr(float(value))
    return text[:-2] if text.endswith(".0") else text
