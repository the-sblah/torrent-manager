"""Keeping the local mirror in step with every instance.

One task per instance, supervised by a pool; failure is handled per
instance, so one unreachable seedbox never breaks the page.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import random
import time
from operator import attrgetter
from typing import Any

from tm import logging as tm_logging
from tm import metrics
from tm.config import Poll as PollConfig
from tm.models import (
    INSTANCE_OK,
    INSTANCE_UNAUTHORISED,
    INSTANCE_UNREACHABLE,
    Instance,
    Torrent,
    TorrentRef,
    TorrentTracker,
    state_group,
)
from tm.qbit import BannedError, Client, QbitError, UnauthorisedError, qbit_id
from tm.qbit import Config as QbitConfig
from tm.qbit import Pool as ClientPool
from tm.qbit.view import FIELD_MAP, View
from tm.qbit.view import Torrent as ViewTorrent
from tm.sse import EVENT_INSTANCE, Change, Hub
from tm.store import SAMPLE_BUCKET, Store, host_from_announce

__all__ = ["Poller"]

#: Bounds how many per-torrent tracker lookups one slow cycle performs.
#: Each needs its own request, so this is deliberately far smaller than a
#: poll's torrent count.
ATTRIBUTION_BATCH = 40

#: How often the pool reconciles its workers with the database.
RECONCILE_INTERVAL = 15.0

#: After an action, how long an instance is polled faster than its interval,
#: and how fast. qBittorrent answers from a view it refreshes every 1.5 s, so
#: the poll made at once often predates the change.
HURRY_FOR = 10.0
HURRY_INTERVAL = 2.0

#: The settings of an instance that change how it is polled, or how often.
_SETTINGS = attrgetter("base_url", "username", "password", "tls_skip_verify", "poll_interval")

#: How often what the store holds in memory is written.
PERSIST_INTERVAL = 300.0


def to_model(view_torrent: ViewTorrent) -> Torrent:
    return Torrent(
        hash=view_torrent.hash,
        hash_v2=view_torrent.hash_v2,
        name=view_torrent.name,
        size=view_torrent.size,
        progress=view_torrent.progress,
        state=view_torrent.state,
        state_group=state_group(view_torrent.state),
        dl_speed=view_torrent.dl_speed,
        up_speed=view_torrent.up_speed,
        downloaded=view_torrent.downloaded,
        uploaded=view_torrent.uploaded,
        ratio=view_torrent.ratio,
        eta=view_torrent.eta,
        added_on=view_torrent.added_on,
        completion_on=view_torrent.completion_on,
        seeding_time=view_torrent.seeding_time,
        category=view_torrent.category,
        tags=view_torrent.tags,
        save_path=view_torrent.save_path,
    )


def changed_fields(raw: dict[str, Any], view_torrent: ViewTorrent) -> dict[str, Any]:
    """Translate the raw qBittorrent field names that moved into the API's
    names and values, so a delta carries only what actually changed."""
    out: dict[str, Any] = {}
    for qb_field in raw:
        api_field = FIELD_MAP.get(qb_field)
        if api_field is None:
            continue
        value, ok = view_torrent.api_value(api_field)
        if ok:
            out[api_field] = value
    if "state" in raw:
        out["state_group"] = state_group(view_torrent.state)
    # The identity has to travel with every delta, or a client cannot tell
    # which row moved. The other half, the instance, is the caller's to add.
    out["hash"] = view_torrent.hash
    return out


class _Worker:
    """Polls one instance."""

    def __init__(self, poller: Poller, instance: Instance) -> None:
        self.poller = poller
        self.instance = instance
        self.view = View()
        self._log = tm_logging.get("poller").bind(instance=instance.id, instance_name=instance.name)
        self.backoff = 0.0
        self.failures = 0
        # Never yet: the monotonic clock counts from boot, so 0 would hold it
        # back on a machine up for less than the interval.
        self.last_tracker = -math.inf
        self.sampled_bucket = -1
        self.stale = False
        self._hurry_until = -math.inf
        self._wake = asyncio.Event()

    def update(self, instance: Instance) -> None:
        if _SETTINGS(instance) != _SETTINGS(self.instance):
            self._wake.set()
        self.instance = instance

    def hurry(self) -> None:
        # In a hurry already, the next poll is close enough: a script that
        # acts on torrents one by one does not get a poll for each.
        if time.monotonic() >= self._hurry_until:
            self._wake.set()
        self._hurry_until = time.monotonic() + HURRY_FOR

    def _interval(self) -> float:
        interval = float(self.instance.poll_every(int(self.poller.cfg.interval.total_seconds())))
        hurried = time.monotonic() < self._hurry_until
        return min(interval, HURRY_INTERVAL) if hurried else interval

    async def run(self) -> None:
        self._log.info("polling started")
        try:
            while True:
                started = time.perf_counter()
                try:
                    await self.poll()
                except asyncio.CancelledError:
                    raise
                except Exception as err:
                    metrics.instance_poll_duration.labels(instance=self.instance.name).observe(
                        time.perf_counter() - started
                    )
                    wait = await self._handle_failure(err)
                else:
                    metrics.instance_poll_duration.labels(instance=self.instance.name).observe(
                        time.perf_counter() - started
                    )
                    await self._handle_success()
                    wait = self._interval()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), wait)
                self._wake.clear()
        except asyncio.CancelledError:
            self._log.info("polling stopped")
            raise

    async def _handle_failure(self, err: Exception) -> float:
        """Apply backoff and mark the instance, distinguishing bad
        credentials — which waiting will not fix — from a transport problem."""
        self.failures += 1
        if isinstance(err, UnauthorisedError | BannedError):
            state, result = INSTANCE_UNAUTHORISED, "auth_error"
        else:
            state, result = INSTANCE_UNREACHABLE, "error"

        metrics.instance_polls.labels(instance=self.instance.name, outcome=result).inc()
        metrics.instance_up.labels(instance=self.instance.name).set(0)

        # Log the transition loudly, then rarely: a permanently broken
        # instance must not produce a gigabyte of identical lines.
        if self.failures == 1 or self.failures % 20 == 0:
            self._log.warning("poll failed", failures=self.failures, error=str(err))

        if not self.stale:
            with contextlib.suppress(Exception):
                await self.poller.store.mark_instance_stale(self.instance.id, True)
            self.stale = True
        with contextlib.suppress(Exception):
            await self.poller.store.set_instance_status(self.instance.id, state, str(err), "", "")
        self.poller.hub.publish(
            EVENT_INSTANCE,
            0,
            {"instance": self.instance.id, "state": state, "error": str(err)},
        )

        # A failure may mean the instance restarted and its delta buffer
        # moved on, so the next success must be a full resync.
        self.view.reset()

        self.backoff = (
            self.poller.cfg.backoff_min.total_seconds() if self.backoff == 0 else self.backoff * 2
        )
        self.backoff = min(self.backoff, self.poller.cfg.backoff_max.total_seconds())
        return self.backoff + random.uniform(0, self.backoff / 4)

    async def _handle_success(self) -> None:
        name = self.instance.name
        metrics.instance_polls.labels(instance=name, outcome="ok").inc()
        metrics.instance_up.labels(instance=name).set(1)
        metrics.instance_last_success.labels(instance=name).set(time.time())

        if self.failures:
            self._log.info("instance recovered", failures=self.failures)
        self.failures, self.backoff = 0, 0.0

        if self.stale:
            with contextlib.suppress(Exception):
                await self.poller.store.mark_instance_stale(self.instance.id, False)
            self.stale = False

        api_version = app_version = ""
        with contextlib.suppress(Exception):
            client = await self._client()
            api_version, app_version = client.versions
            if api_version:
                metrics.instance_api_version.labels(
                    instance=name, api=api_version, app=app_version
                ).set(1)
        with contextlib.suppress(Exception):
            await self.poller.store.set_instance_status(
                self.instance.id, INSTANCE_OK, "", api_version, app_version
            )

    async def _client(self) -> Client:
        return await self.poller.clients.get(
            self.instance.id,
            QbitConfig(
                base_url=self.instance.base_url,
                username=self.instance.username,
                password=self.instance.password,
                tls_skip_verify=self.instance.tls_skip_verify,
                timeout=self.poller.cfg.timeout.total_seconds(),
            ),
        )

    async def poll(self) -> None:
        """One cycle: sync, apply, publish, then the slow-cadence work."""
        client = await self._client()
        data = await client.sync_main_data(self.view.rid)
        if data.full_update:
            metrics.instance_resyncs.labels(instance=self.instance.name).inc()

        changed, removed = self.view.apply(data)
        if data.full_update:
            # A full update lists everything the instance holds; rows the
            # store still has beyond that vanished while nobody was looking,
            # across a restart for instance.
            # An empty list is far likelier a glitch than an instance
            # emptied by hand, and acting on it would wipe the mirror.
            present = {t.hash for t in self.view.all()}
            if present:
                known = await self.poller.store.instance_hashes(self.instance.id)
                removed = sorted(set(removed) | (known - present))
        await self._apply_changes(changed, removed)
        self._update_gauges()

        now = time.monotonic()
        # Slow-cadence work, deliberately outside the hot path.
        if now - self.last_tracker >= self.poller.cfg.tracker_refresh.total_seconds():
            self.last_tracker = now
            try:
                await self._refresh_attribution(client)
            except asyncio.CancelledError:
                raise
            except Exception as err:
                self._log.warning("refreshing tracker attribution", error=str(err))
        # By the clock that files the samples: five minutes after the last one
        # is now and then two buckets further.
        bucket = int(time.time()) // SAMPLE_BUCKET
        if bucket != self.sampled_bucket:
            self.sampled_bucket = bucket
            try:
                await self.poller.store.write_samples(
                    self.instance.id, [to_model(t) for t in self.view.all()]
                )
            except asyncio.CancelledError:
                raise
            except Exception as err:
                self._log.warning("writing history samples", error=str(err))

    async def _apply_changes(self, changed: dict[str, dict[str, Any]], removed: list[str]) -> None:
        """Write a sync delta to the store and publish it.

        The store has it first: the SSE hub only ever forwards what a query
        would already answer, so a reconnecting client and a live one see
        the same thing. What decides something is on disk by then; see
        :mod:`tm.store.deferred` for what may still be in memory.
        """
        if not changed and not removed:
            return

        hashes: list[str] = []
        rows: list[Torrent] = []
        for torrent_hash in changed:
            view_torrent = self.view.torrent(torrent_hash)
            if view_torrent is None:
                continue
            hashes.append(view_torrent.hash)
            rows.append(to_model(view_torrent))

        if rows:
            await self.poller.store.upsert_torrents(self.instance.id, rows)
        if removed:
            await self.poller.store.delete_torrents(self.instance.id, removed)

        # Read back the enriched rows: tracker attribution, risk and
        # cross-seed counts live only in the database, and subscribers
        # filter on them.
        enriched = await self.poller.store.torrents_by_hashes(self.instance.id, hashes)
        by_hash = {t.hash: t for t in enriched}

        changes: list[Change] = []
        for torrent_hash, raw in changed.items():
            view_torrent = self.view.torrent(torrent_hash)
            if view_torrent is None:
                continue
            full = by_hash.get(view_torrent.hash)
            if full is None:
                continue
            fields = {"instance": self.instance.id, **changed_fields(raw, view_torrent)}
            changes.append(Change(fields=fields, full=full))

        refs = [TorrentRef(instance=self.instance.id, hash=h) for h in removed]
        self.poller.hub.publish_delta(self.poller.store.revision, changes, refs)

    async def _refresh_attribution(self, client: Client) -> None:
        """Resolve announce hosts to trackers for torrents not looked up
        recently.

        Each needs its own request, so this runs on the slow cadence and in
        bounded batches.
        """
        cutoff = int(time.time() - self.poller.cfg.tracker_refresh.total_seconds() * 10)
        hashes = await self.poller.store.stale_attributions(
            self.instance.id, cutoff, ATTRIBUTION_BATCH
        )
        for torrent_hash, hash_v2 in hashes:
            try:
                announces = await client.trackers(qbit_id(torrent_hash, hash_v2))
            except QbitError as err:
                # One torrent qBittorrent will not answer for must not hold
                # up the batch: it sorts first, so it would every cycle.
                self._log.warning("reading a torrent's trackers", hash=torrent_hash, error=str(err))
                continue
            await self.poller.store.set_torrent_trackers(
                TorrentRef(instance=self.instance.id, hash=torrent_hash),
                [
                    TorrentTracker(
                        url=a.url,
                        host=host_from_announce(a.url),
                        status=a.status,
                        message=a.msg,
                    )
                    for a in announces
                ],
            )
        if hashes:
            self._log.debug("refreshed tracker attribution", torrents=len(hashes))

    def _update_gauges(self) -> None:
        """Recompute this instance's metric series from the view, which is
        already in memory and authoritative."""
        name = self.instance.name
        size = uploaded = downloaded = up_speed = dl_speed = 0
        by_group: dict[str, int] = {}
        for torrent in self.view.all():
            size += torrent.size
            uploaded += torrent.uploaded
            downloaded += torrent.downloaded
            up_speed += torrent.up_speed
            dl_speed += torrent.dl_speed
            group = state_group(torrent.state)
            by_group[group] = by_group.get(group, 0) + 1

        for group in ("downloading", "seeding", "paused", "checking", "errored"):
            metrics.torrents.labels(instance=name, state_group=group).set(by_group.get(group, 0))
        metrics.torrent_bytes.labels(instance=name).set(size)
        metrics.uploaded_bytes.labels(instance=name).set(uploaded)
        metrics.downloaded_bytes.labels(instance=name).set(downloaded)
        metrics.transfer_speed.labels(instance=name, way="up").set(up_speed)
        metrics.transfer_speed.labels(instance=name, way="down").set(dl_speed)


class Poller:
    """Supervises one worker per enabled instance and reconciles that set
    with the database as instances are added, edited or removed."""

    def __init__(self, store: Store, hub: Hub, clients: ClientPool, cfg: PollConfig) -> None:
        self.store = store
        self.hub = hub
        self.clients = clients
        self.cfg = cfg
        self._log = tm_logging.get("poller")
        self._workers: dict[int, tuple[_Worker, asyncio.Task[None]]] = {}
        self._reload = asyncio.Event()
        self._last_persist = time.monotonic()

    def reload(self) -> None:
        """Reconcile now rather than at the next tick.

        Called after an instance is added, edited or deleted, so a
        correction takes effect immediately instead of up to 15s later.
        """
        self._reload.set()

    def hurry(self, instance_id: int) -> None:
        """Poll one instance now, and often for a few seconds: something was
        just asked of it, and its result should not wait a whole interval."""
        if instance_id in self._workers:
            self._workers[instance_id][0].hurry()

    async def run(self) -> None:
        try:
            while True:
                await self._reconcile()
                await self._persist_due()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._reload.wait(), timeout=RECONCILE_INTERVAL)
                self._reload.clear()
        except asyncio.CancelledError:
            await self._stop_all()
            raise

    async def _persist_due(self) -> None:
        """Have the store write what it holds, every few minutes.

        Here rather than in the workers: an instance that stops answering
        must not keep the others' readings, or its own last ones, in memory.
        """
        if time.monotonic() - self._last_persist < PERSIST_INTERVAL:
            return
        self._last_persist = time.monotonic()
        try:
            await self.store.persist()
        except Exception as err:
            self._log.warning("writing held data", error=str(err))

    async def _reconcile(self) -> None:
        """Start workers for new instances, stop them for removed or
        disabled ones, and leave the rest alone."""
        try:
            instances = await self.store.list_instances(totals=False)
        except Exception as err:
            self._log.error("listing instances", error=str(err))
            return

        # An instance whose password will not decrypt is listed and editable
        # but not polled: retrying it every few seconds would only fill the
        # log with the same failure.
        want = {i.id: i for i in instances if i.enabled and not i.undecryptable}

        for instance_id in list(self._workers):
            worker, task = self._workers[instance_id]
            instance = want.get(instance_id)
            replaced = instance is not None and instance.created_at != worker.instance.created_at
            if instance is None or replaced:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
                del self._workers[instance_id]
                if replaced:
                    self.store.forget_held(instance_id)
                continue
            worker.update(instance)

        for instance_id, instance in want.items():
            if instance_id in self._workers:
                continue
            worker = _Worker(self, instance)
            task = asyncio.create_task(worker.run(), name=f"poll-{instance.name}")
            self._workers[instance_id] = (worker, task)

        await self.clients.retain(want)

    async def _stop_all(self) -> None:
        workers = list(self._workers.values())
        self._workers.clear()
        for _, task in workers:
            task.cancel()
        for _, task in workers:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
