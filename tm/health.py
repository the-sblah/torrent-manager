"""Probing trackers: whether each site and announce host answers.

A probe is one GET of a host's root, from where tm runs, without following
redirects. Any HTTP answer below 500 is up — a login page, a 404 from an
announce host, a Cloudflare challenge all prove the host is there; a 5xx
(Cloudflare's 52x included), a timeout, a TLS or DNS failure is down. Only
the origin is ever asked for: an announce URL's path carries the passkey.
"""

from __future__ import annotations

import asyncio
import contextlib
import time

import httpx

from tm import logging as tm_logging
from tm.config import Health
from tm.store.health import Probe

__all__ = ["STARTUP_DELAY", "TrackerHealthProbe", "probe"]

#: Let the first poll attribute torrents before the first round.
STARTUP_DELAY = 30.0
#: Probes running at once.
CONCURRENCY = 8
USER_AGENT = "tm-health"


async def probe(client: httpx.AsyncClient, target: str) -> tuple[bool, int, int, str]:
    """``(up, status, ms, error)`` for one origin."""
    started = time.monotonic()
    try:
        response = await client.get(target + "/")
    except httpx.TimeoutException:
        return False, 0, _ms(started), "timed out"
    except httpx.HTTPError as err:
        return False, 0, _ms(started), _reason(err)
    status = response.status_code
    up = status < 500
    return up, status, _ms(started), "" if up else f"HTTP {status}"


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def _reason(err: httpx.HTTPError) -> str:
    text = str(err) or type(err).__name__
    lowered = text.lower()
    if "name or service not known" in lowered or "nodename nor servname" in lowered:
        return "DNS: name not found"
    if "temporary failure in name resolution" in lowered:
        # SERVFAIL: the domain's name servers do not answer, or answer wrong.
        return "DNS: no answer"
    if "certificate" in lowered or "ssl" in lowered:
        return f"TLS: {text}"
    return text


class TrackerHealthProbe:
    """A ``run`` loop plus a ``trigger``, like the other workers."""

    def __init__(
        self,
        store: object,
        cfg: Health,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.store = store
        self.cfg = cfg
        self.transport = transport
        self._log = tm_logging.get("health")
        self._wake = asyncio.Event()

    @property
    def enabled(self) -> bool:
        return self.cfg.interval.total_seconds() > 0

    def trigger(self) -> None:
        self._wake.set()

    async def once(self) -> list[Probe]:
        """Probe every target once and record the round."""
        store = self.store
        targets = await store.health_targets()  # type: ignore[attr-defined]
        if not targets:
            return []
        at = int(time.time())
        limit = asyncio.Semaphore(CONCURRENCY)
        async with httpx.AsyncClient(
            timeout=self.cfg.timeout.total_seconds(),
            follow_redirects=False,
            headers={"User-Agent": USER_AGENT},
            transport=self.transport,
        ) as client:

            async def one(tracker_id: int, kind: str, target: str) -> Probe:
                async with limit:
                    up, status, ms, error = await probe(client, target)
                return (tracker_id, kind, target, at, up, status, ms, error)

            probes = await asyncio.gather(*(one(*t) for t in targets))
        await store.record_probes(  # type: ignore[attr-defined]
            probes, before=at - int(self.cfg.retain.total_seconds())
        )
        down = [p[2] for p in probes if not p[4]]
        self._log.info("trackers probed", targets=len(probes), down=len(down))
        return list(probes)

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
                self._log.error("tracker probes failed", error=str(err))
