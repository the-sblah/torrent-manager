"""The only way state changes reach an instance.

Every write is resolved against the mirror, validated, grouped per
instance, dispatched, and audited — so validation and audit cannot be
bypassed by a handler taking a shortcut.
"""

from __future__ import annotations

import asyncio
import base64
import json
import posixpath
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from tm import logging as tm_logging
from tm import metrics, policy
from tm.config import Actions as ActionsConfig
from tm.config import Poll as PollConfig
from tm.models import AuditEntry, Policy, TorrentRef, TorrentTracker
from tm.qbit import AddOptions, Client, Limits, NamedFile, Pool
from tm.qbit import Config as QbitConfig
from tm.sse import EVENT_ACTION, Hub
from tm.store import NotFoundError, Store
from tm.store.hosts import host_from_announce
from tm.torrentfile.bencode import BencodeError
from tm.torrentfile.meta import parse_meta

__all__ = [
    "ACTIONS",
    "AddRequest",
    "AddResult",
    "AddSource",
    "ConfirmationRequired",
    "Dispatcher",
    "Params",
    "PathNotAllowed",
    "Preflight",
    "Request",
    "Result",
    "UnknownAction",
    "ValidationFailed",
]

# Action names, as they arrive on the wire.
START = "start"
STOP = "stop"
FORCE_START = "force_start"
RECHECK = "recheck"
REANNOUNCE = "reannounce"
SET_CATEGORY = "set_category"
ADD_TAGS = "add_tags"
REMOVE_TAGS = "remove_tags"
SET_LOCATION = "set_location"
SET_LIMITS = "set_limits"
SET_AUTO_TMM = "set_auto_tmm"
DELETE = "delete"
CROSS_SEED = "cross_seed"
REMOVE_PUBLIC_TRACKERS = "remove_public_trackers"

ACTIONS = frozenset(
    {
        START,
        STOP,
        FORCE_START,
        RECHECK,
        REANNOUNCE,
        SET_CATEGORY,
        ADD_TAGS,
        REMOVE_TAGS,
        SET_LOCATION,
        SET_LIMITS,
        SET_AUTO_TMM,
        DELETE,
        CROSS_SEED,
        REMOVE_PUBLIC_TRACKERS,
    }
)


class ValidationFailed(Exception):
    """A request the caller can fix."""


class ConfirmationRequired(Exception):
    """A destructive action that needs an explicit confirm."""


class PathNotAllowed(Exception):
    """A move target outside an instance's allowed prefixes."""


class UnknownAction(Exception):
    """An action name this build does not implement."""


@dataclass(slots=True)
class Params:
    """Whatever an action needs. Unused fields are ignored."""

    category: str = ""
    tags: list[str] = field(default_factory=list)
    path: str = ""
    enabled: bool | None = None
    delete_files: bool = False
    confirm: bool = False
    upload: int | None = None
    download: int | None = None
    ratio: float | None = None
    seeding_time: int | None = None
    to_instance: int = 0
    save_path: str = ""
    skip_checking: bool = False
    #: set_category only: create the category on an instance that lacks it,
    #: rather than failing there. The library sets this when it writes a
    #: subcategory's mapped name back; the torrent table's own action does
    #: not, since it only offers categories the instance already has.
    create_missing: bool = False
    #: set_category only: leave alone any torrent under automatic torrent
    #: management. For those qBittorrent moves the files to the category's
    #: save path, and a cross-seed sharing that data with other torrents
    #: would take it out from under them. Skipped torrents are reported.
    keep_files: bool = False


@dataclass(slots=True)
class Request:
    """One action over a set of targets."""

    action: str
    targets: list[TorrentRef] = field(default_factory=list)
    params: Params = field(default_factory=Params)
    #: "ui", "cli" or "system", recorded in the audit log.
    actor: str = "system"


@dataclass(slots=True)
class InstanceResult:
    """The per-instance outcome of a dispatch."""

    instance: int
    name: str = ""
    count: int = 0
    error: str = ""
    # Targets deliberately left alone; see Params.keep_files.
    skipped: int = 0

    def as_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"instance": self.instance, "count": self.count}
        if self.name:
            out["instance_name"] = self.name
        if self.error:
            out["error"] = self.error
        if self.skipped:
            out["skipped"] = self.skipped
        return out


@dataclass(slots=True)
class Result:
    """What the caller gets back.

    A partial failure is reported as both halves, because the operator needs
    to know which happened.
    """

    ok: list[InstanceResult] = field(default_factory=list)
    failed: list[InstanceResult] = field(default_factory=list)

    @property
    def partial(self) -> bool:
        return bool(self.ok) and bool(self.failed)

    @property
    def outcome(self) -> str:
        if self.partial:
            return "partial"
        return "error" if self.failed else "ok"

    def as_json(self) -> dict[str, Any]:
        return {
            "ok": [r.as_json() for r in self.ok],
            "failed": [r.as_json() for r in self.failed],
        }


@dataclass(slots=True)
class AddSource:
    """One thing to add: a .torrent's bytes, or a magnet link. ``name`` is
    what it is called in the result — a file name, a release title."""

    name: str = ""
    data: bytes = b""
    magnet: str = ""


@dataclass(slots=True)
class AddRequest:
    instance: int
    sources: list[AddSource]
    category: str = ""
    tags: list[str] = field(default_factory=list)
    save_path: str = ""
    # True stopped, False started, None the instance's own default.
    paused: bool | None = None
    skip_checking: bool = False
    sequential_dl: bool = False
    first_last_piece: bool = False
    limits: Limits = field(default_factory=Limits)
    actor: str = "system"
    #: Where it came from, for the audit log: "upload", "prowlarr",
    #: "tracker:<slug>#<id>".
    origin: str = ""


@dataclass(slots=True)
class AddResult:
    added: list[dict[str, str]] = field(default_factory=list)
    duplicates: list[dict[str, str]] = field(default_factory=list)
    failed: list[dict[str, str]] = field(default_factory=list)

    @property
    def outcome(self) -> str:
        if self.failed and (self.added or self.duplicates):
            return "partial"
        return "error" if self.failed else "ok"

    def as_json(self) -> dict[str, Any]:
        return {"added": self.added, "duplicates": self.duplicates, "failed": self.failed}


_BTIH = re.compile(r"xt=urn:btih:([0-9a-fA-F]{40}|[A-Za-z2-7]{32})(?:&|$)")


def magnet_infohash(magnet: str) -> str:
    """The v1 infohash of a magnet link, as lowercase hex; '' if none."""
    match = _BTIH.search(magnet)
    if not match:
        return ""
    value = match.group(1)
    if len(value) == 32:
        return base64.b32decode(value.upper()).hex()
    return value.lower()


@dataclass(slots=True)
class Obligation:
    """An open tracker obligation on a torrent about to be deleted or moved."""

    ref: TorrentRef
    name: str
    tracker: str
    risk: str
    detail: str

    def as_json(self) -> dict[str, Any]:
        return {
            "ref": self.ref.model_dump(),
            "name": self.name,
            "tracker": self.tracker,
            "risk": self.risk,
            "detail": self.detail,
        }


@dataclass(slots=True)
class Preflight:
    """What an action is about to affect, so the UI can name the blast
    radius: how many torrents, on which instances, how large, and which
    still owe their tracker something."""

    torrents: int = 0
    size_bytes: int = 0
    instances: list[InstanceResult] = field(default_factory=list)
    obligations: list[Obligation] = field(default_factory=list)
    unregistered: int = 0

    def as_json(self) -> dict[str, Any]:
        return {
            "torrents": self.torrents,
            "size_bytes": self.size_bytes,
            "instances": [i.as_json() for i in self.instances],
            "obligations": [o.as_json() for o in self.obligations],
            "unregistered": self.unregistered,
        }


def _short(value: str) -> str:
    return value[:8] if len(value) > 8 else value


def allowed_path(target: str, prefixes: list[str]) -> bool:
    """Whether *target* sits under one of the prefixes.

    The comparison is on path boundaries, so ``/data2`` does not pass a
    ``/data`` prefix.
    """
    for raw in prefixes:
        prefix = posixpath.normpath(raw.strip())
        if not prefix or prefix == ".":
            continue
        if target == prefix or target.startswith(prefix.rstrip("/") + "/"):
            return True
    return False


class Dispatcher:
    """Performs actions."""

    def __init__(
        self,
        store: Store,
        clients: Pool,
        hub: Hub,
        cfg: ActionsConfig,
        poll: PollConfig,
        hurry: Callable[[int], None] = lambda instance_id: None,
    ) -> None:
        self.store = store
        self.clients = clients
        self.hub = hub
        self.cfg = cfg
        self.poll = poll
        # Has an instance polled soon, so what was asked of it shows.
        self._hurry = hurry
        self._log = tm_logging.get("action")

    async def do(self, request: Request) -> Result:
        """Run one action end to end.

        It deliberately does not write torrent state into the store on
        success: the row flips when a poll confirms it. One is made at once
        rather than an interval later; the UI hides what latency is left with
        a pending marker, and an entire class of divergence bug is gone.
        """
        started = time.perf_counter()
        try:
            self._validate(request)
        except Exception:
            metrics.actions.labels(action=request.action, outcome="error").inc()
            raise

        # Resolve every target before anything is sent: an unknown pair
        # fails the whole request rather than half-applying it.
        found, missing = await self.store.existing_refs(request.targets)
        if missing:
            metrics.actions.labels(action=request.action, outcome="error").inc()
            raise ValidationFailed(
                f"{len(missing)} target(s) not found, first is instance "
                f"{missing[0].instance} hash {missing[0].hash}"
            )

        by_instance: dict[int, list[str]] = {}
        for ref in found:
            by_instance.setdefault(ref.instance, []).append(ref.hash)

        if request.action == SET_LOCATION:
            await self._check_paths(by_instance, request.params.path)

        if request.action == CROSS_SEED:
            result = await self._cross_seed(request, by_instance)
            self._hurry(request.params.to_instance)
            await self._finish(request, result, started, None)
            return result

        async def apply(instance_id: int, hashes: list[str]) -> InstanceResult:
            try:
                name, skipped = await self._apply_to_instance(instance_id, hashes, request)
            except Exception as err:
                name = getattr(err, "instance_name", "")
                return InstanceResult(
                    instance=instance_id, name=name, count=len(hashes), error=str(err)
                )
            return InstanceResult(
                instance=instance_id, name=name, count=len(hashes) - skipped, skipped=skipped
            )

        try:
            outcomes = await asyncio.wait_for(
                asyncio.gather(*(apply(i, h) for i, h in by_instance.items())),
                timeout=self.cfg.timeout.total_seconds(),
            )
        except TimeoutError as err:
            await self._finish(request, Result(), started, err)
            raise ValidationFailed(
                f"the action did not finish within {self.cfg.timeout.total_seconds():.0f}s"
            ) from err

        result = Result()
        for outcome in outcomes:
            (result.failed if outcome.error else result.ok).append(outcome)

        for ok in result.ok:
            self._hurry(ok.instance)

        # The mirror will catch up on the next poll, but a delete is worth
        # reflecting immediately: the row is gone, and leaving it visible
        # invites a second attempt.
        if request.action == DELETE:
            for ok in result.ok:
                try:
                    await self.store.delete_torrents(ok.instance, by_instance[ok.instance])
                except Exception as err:
                    self._log.warning(
                        "clearing deleted torrents from mirror",
                        instance=ok.instance,
                        error=str(err),
                    )

        await self._finish(request, result, started, None)
        return result

    async def _finish(
        self, request: Request, result: Result, started: float, failure: Exception | None
    ) -> None:
        """Record metrics, write the audit row and notify other tabs."""
        duration = time.perf_counter() - started
        outcome = "error" if failure is not None else result.outcome
        metrics.actions.labels(action=request.action, outcome=outcome).inc()
        metrics.action_duration.labels(action=request.action).observe(duration)

        if failure is not None:
            detail = str(failure)
        else:
            detail = "; ".join(f"{f.name}: {f.error}" for f in result.failed)

        try:
            await self.store.write_audit(
                AuditEntry(
                    actor=request.actor or "system",
                    action=request.action,
                    instance=request.targets[0].instance if request.targets else 0,
                    targets=request.targets,
                    params=json.dumps(_params_json(request.params)),
                    outcome=outcome,
                    detail=detail,
                    duration_ms=int(duration * 1000),
                )
            )
        except Exception as err:
            # A failed audit write must not turn a successful action into a
            # failed one; it is logged loudly instead.
            self._log.error("writing audit entry", error=str(err))

        self._log.info(
            "action dispatched",
            action=request.action,
            targets=len(request.targets),
            outcome=outcome,
            duration_ms=int(duration * 1000),
            **({"detail": detail} if detail else {}),
        )
        self.hub.publish(
            EVENT_ACTION,
            0,
            {"action": request.action, "outcome": outcome, "targets": len(request.targets)},
        )

    def _validate(self, request: Request) -> None:
        """Check the request shape before anything is resolved."""
        if not request.targets:
            raise ValidationFailed("no targets")
        if len(request.targets) > self.cfg.max_batch:
            raise ValidationFailed(
                f"{len(request.targets)} targets exceeds the limit of {self.cfg.max_batch}"
            )
        for ref in request.targets:
            if ref.instance == 0 or not ref.hash.strip():
                raise ValidationFailed("every target needs an instance and a hash")

        action, params = request.action, request.params
        if action in (START, STOP, RECHECK, REANNOUNCE, SET_CATEGORY, REMOVE_PUBLIC_TRACKERS):
            # An empty category is legal: it clears the category.
            return
        if action in (FORCE_START, SET_AUTO_TMM):
            if params.enabled is None:
                raise ValidationFailed(f"{action} needs params.enabled")
        elif action in (ADD_TAGS, REMOVE_TAGS):
            if not params.tags:
                raise ValidationFailed(f"{action} needs params.tags")
            for tag in params.tags:
                if "," in tag:
                    raise ValidationFailed(f"tag {tag!r} must not contain a comma")
        elif action == SET_LIMITS:
            if all(
                v is None
                for v in (params.upload, params.download, params.ratio, params.seeding_time)
            ):
                raise ValidationFailed("set_limits needs at least one limit")
        elif action == SET_LOCATION:
            if not params.path.strip():
                raise ValidationFailed("set_location needs params.path")
            if not params.confirm:
                raise ConfirmationRequired("set_location moves data and needs params.confirm")
        elif action == DELETE:
            if self.cfg.require_delete_confirmation and not params.confirm:
                raise ConfirmationRequired("delete needs params.confirm")
        elif action == CROSS_SEED:
            if params.to_instance == 0:
                raise ValidationFailed("cross_seed needs params.to_instance")
        else:
            raise UnknownAction(f"{action!r}")

    async def _check_paths(self, by_instance: dict[int, list[str]], target: str) -> None:
        """Validate a move target against each instance's allowed prefixes,
        and against traversal."""
        clean = posixpath.normpath(target)
        if clean != target and clean + "/" != target:
            # Reject anything that normalises differently: "/data/../etc" is
            # not the path the operator thinks they typed.
            raise PathNotAllowed(f"{target!r} is not a normalised path (did you mean {clean!r}?)")
        if ".." in target:
            raise PathNotAllowed(f"{target!r} contains a parent traversal")

        for instance_id in by_instance:
            instance = await self.store.get_instance(instance_id)
            if not instance.allowed_paths:
                continue  # no prefixes configured means any path is allowed
            if not allowed_path(clean, instance.allowed_paths):
                raise PathNotAllowed(
                    f"{instance.name} does not allow {target!r} "
                    f"(allowed: {', '.join(instance.allowed_paths)})"
                )

    async def _client_for(self, instance_id: int) -> tuple[str, Client]:
        instance = await self.store.get_instance(instance_id)
        if instance.undecryptable:
            err = ValidationFailed("stored password cannot be decrypted")
            err.instance_name = instance.name  # type: ignore[attr-defined]
            raise err
        client = await self.clients.get(
            instance.id,
            QbitConfig(
                base_url=instance.base_url,
                username=instance.username,
                password=instance.password,
                tls_skip_verify=instance.tls_skip_verify,
                timeout=self.poll.timeout.total_seconds(),
            ),
        )
        return instance.name, client

    async def _apply_to_instance(
        self, instance_id: int, hashes: list[str], request: Request
    ) -> tuple[str, int]:
        """Send one batched call per instance, and return the instance's
        name and how many targets were deliberately skipped.

        qBittorrent accepts pipe-separated hash lists, so a 500-torrent
        action is one request.
        """
        name, client = await self._client_for(instance_id)
        params = request.params
        skipped = 0

        match request.action:
            case "start":
                await client.start(hashes)
            case "stop":
                await client.stop(hashes)
            case "force_start":
                await client.set_force_start(hashes, bool(params.enabled))
            case "set_auto_tmm":
                await client.set_auto_management(hashes, bool(params.enabled))
            case "recheck":
                await client.recheck(hashes)
            case "reannounce":
                await client.reannounce(hashes)
            case "set_category":
                if params.keep_files:
                    moving = await client.auto_managed(hashes)
                    skipped = sum(1 for h in hashes if h.lower() in moving)
                    hashes = [h for h in hashes if h.lower() not in moving]
                if hashes:
                    if params.create_missing:
                        await client.ensure_category(params.category)
                    await client.set_category(hashes, params.category)
            case "add_tags":
                await client.add_tags(hashes, params.tags)
            case "remove_tags":
                await client.remove_tags(hashes, params.tags)
            case "set_location":
                await client.set_location(hashes, params.path)
            case "set_limits":
                await client.set_limits(
                    hashes,
                    Limits(
                        upload_bytes=params.upload,
                        download_bytes=params.download,
                        ratio=params.ratio,
                        seeding_time=params.seeding_time,
                    ),
                )
            case "delete":
                await client.delete(hashes, params.delete_files)
            case "remove_public_trackers":
                skipped = await self._remove_public_trackers(instance_id, client, hashes)
            case _:
                raise UnknownAction(f"{request.action!r}")
        return name, skipped

    async def _remove_public_trackers(
        self, instance_id: int, client: Client, hashes: list[str]
    ) -> int:
        """Drop the announces that belong to no known tracker, torrent by
        torrent, since each one carries its own list. Returns how many had
        nothing to remove.

        The announce list is re-read from qBittorrent, not taken from the
        store, so the URLs removed are exactly the ones it holds. The store
        is then updated from what remains, so the flag clears now rather
        than at the next tracker refresh.
        """
        skipped = 0
        for torrent_hash in hashes:
            ref = TorrentRef(instance=instance_id, hash=torrent_hash)
            public = await self.store.public_hosts(ref)
            announces = await client.trackers(torrent_hash)
            remove = [a.url for a in announces if host_from_announce(a.url) in public]
            # Never strip a torrent bare: something known has to remain.
            if not remove or len(remove) == len(announces):
                skipped += 1
                continue
            await client.remove_trackers(torrent_hash, remove)
            await self.store.set_torrent_trackers(
                ref,
                [
                    TorrentTracker(
                        url=a.url, host=host_from_announce(a.url), status=a.status, message=a.msg
                    )
                    for a in announces
                    if a.url not in remove
                ],
            )
        return skipped

    async def _cross_seed(self, request: Request, by_instance: dict[int, list[str]]) -> Result:
        """Add torrents that already exist on one instance to another,
        pointed at the existing data.

        The .torrent is exported from the source instance rather than
        re-fetched from the tracker, so this costs the tracker nothing.
        """
        result = Result()
        try:
            target = await self.store.get_instance(request.params.to_instance)
        except NotFoundError as err:
            raise ValidationFailed(f"target instance: {err}") from err
        target_name, target_client = await self._client_for(target.id)

        for source_id, hashes in by_instance.items():
            if source_id == target.id:
                result.failed.append(
                    InstanceResult(
                        instance=source_id,
                        name=target_name,
                        count=len(hashes),
                        error="source and target instance are the same",
                    )
                )
                continue
            try:
                source_name, source_client = await self._client_for(source_id)
            except Exception as err:
                result.failed.append(
                    InstanceResult(instance=source_id, count=len(hashes), error=str(err))
                )
                continue

            done = 0
            first_error = ""
            for torrent_hash in hashes:
                try:
                    data = await source_client.export(torrent_hash)
                except Exception as err:
                    first_error = first_error or f"exporting {_short(torrent_hash)}: {err}"
                    continue

                save_path = request.params.save_path
                if not save_path:
                    try:
                        existing = await self.store.get_torrent(
                            TorrentRef(instance=source_id, hash=torrent_hash)
                        )
                        save_path = existing.save_path
                    except NotFoundError:
                        save_path = ""
                try:
                    await target_client.add(
                        AddOptions(
                            files=[NamedFile(name=f"{_short(torrent_hash)}.torrent", data=data)],
                            save_path=save_path,
                            category=request.params.category,
                            tags=request.params.tags,
                            skip_checking=request.params.skip_checking,
                        )
                    )
                except Exception as err:
                    first_error = (
                        first_error or f"adding {_short(torrent_hash)} to {target_name}: {err}"
                    )
                    continue
                done += 1

            if first_error:
                result.failed.append(
                    InstanceResult(
                        instance=source_id,
                        name=source_name,
                        count=len(hashes) - done,
                        error=first_error,
                    )
                )
            if done:
                result.ok.append(InstanceResult(instance=source_id, name=source_name, count=done))
        return result

    async def add(self, request: AddRequest) -> AddResult:
        """Add torrents to one instance, each reported on its own: added,
        already there (a duplicate, not an error), or failed and why.

        A torrent already on the instance is not sent: qBittorrent would
        answer "Fails." for the whole request."""
        started = time.perf_counter()
        result = AddResult()
        instance = await self.store.get_instance(request.instance)
        if request.save_path:
            await self._check_paths({instance.id: []}, request.save_path)
        name, client = await self._client_for(instance.id)

        added_refs: list[TorrentRef] = []
        for source in request.sources:
            label = source.name or "torrent"
            if source.magnet:
                infohash = magnet_infohash(source.magnet)
                if not infohash:
                    result.failed.append(
                        {"source": label, "error": "not a magnet link with an infohash"}
                    )
                    continue
                shown = label
            else:
                try:
                    meta = parse_meta(source.data)
                except BencodeError as err:
                    result.failed.append({"source": label, "error": f"not a torrent file: {err}"})
                    continue
                infohash, shown = meta.infohash, meta.name or label
            ref = TorrentRef(instance=instance.id, hash=infohash)
            try:
                await self.store.get_torrent(ref)
            except NotFoundError:
                pass
            else:
                result.duplicates.append({"hash": infohash, "name": shown})
                continue
            try:
                await client.add(
                    AddOptions(
                        files=[NamedFile(name=f"{infohash}.torrent", data=source.data)]
                        if source.data
                        else [],
                        urls=[source.magnet] if source.magnet else [],
                        save_path=request.save_path,
                        category=request.category,
                        tags=request.tags,
                        paused=request.paused,
                        skip_checking=request.skip_checking,
                        sequential_dl=request.sequential_dl,
                        first_last_piece=request.first_last_piece,
                        limits=request.limits,
                    )
                )
            except Exception as err:
                result.failed.append({"source": label, "name": shown, "error": str(err)})
                continue
            result.added.append({"hash": infohash, "name": shown})
            added_refs.append(ref)

        if result.added:
            self._hurry(instance.id)
        duration = time.perf_counter() - started
        metrics.actions.labels(action="add", outcome=result.outcome).inc()
        metrics.action_duration.labels(action="add").observe(duration)
        try:
            await self.store.write_audit(
                AuditEntry(
                    actor=request.actor,
                    action="add",
                    instance=instance.id,
                    targets=added_refs,
                    params=json.dumps(
                        {
                            "origin": request.origin,
                            "category": request.category,
                            "save_path": request.save_path,
                            "paused": request.paused,
                            "duplicates": len(result.duplicates),
                        }
                    ),
                    outcome=result.outcome,
                    detail="; ".join(f"{f['source']}: {f['error']}" for f in result.failed),
                    duration_ms=int(duration * 1000),
                )
            )
        except Exception as err:
            self._log.error("writing audit entry", error=str(err))
        self._log.info(
            "torrents added",
            instance=name,
            added=len(result.added),
            duplicates=len(result.duplicates),
            failed=len(result.failed),
            origin=request.origin,
        )
        return result

    async def inspect(self, refs: list[TorrentRef]) -> Preflight:
        """Gather the facts a confirmation dialog needs.

        The delete guard does not block the action — sometimes you really do
        need the disk — but it will not let it happen by accident.
        """
        out = Preflight()
        counts: dict[int, InstanceResult] = {}
        policies: dict[str, Policy | None] = {
            k.slug: k.policy for k in await self.store.list_trackers()
        }

        for ref in refs:
            try:
                torrent = await self.store.get_torrent(ref)
            except NotFoundError:
                continue
            out.torrents += 1
            out.size_bytes += torrent.size
            if torrent.unregistered:
                out.unregistered += 1
            entry = counts.setdefault(
                ref.instance, InstanceResult(instance=ref.instance, name=torrent.instance_name)
            )
            entry.count += 1

            if torrent.tracker is None:
                continue
            open_obligation, detail = policy.obligation(torrent, policies.get(torrent.tracker.slug))
            if open_obligation:
                out.obligations.append(
                    Obligation(
                        ref=ref,
                        name=torrent.name,
                        tracker=torrent.tracker.name,
                        risk=torrent.risk,
                        detail=detail,
                    )
                )
        out.instances = list(counts.values())
        return out


def _params_json(params: Params) -> dict[str, Any]:
    """Render params for the audit log, dropping unset fields."""
    return {
        key: value
        for key, value in {
            "category": params.category,
            "tags": params.tags,
            "path": params.path,
            "enabled": params.enabled,
            "delete_files": params.delete_files,
            "confirm": params.confirm,
            "upload": params.upload,
            "download": params.download,
            "ratio": params.ratio,
            "seeding_time": params.seeding_time,
            "to_instance": params.to_instance,
            "save_path": params.save_path,
            "skip_checking": params.skip_checking,
        }.items()
        if value not in (None, "", [], 0, False)
    }
