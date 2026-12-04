"""What the routers need, and the dependencies that guard them."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Any

from fastapi import Depends, Request

from tm import auth as tm_auth
from tm import logging as tm_logging
from tm import metrics
from tm.config import Config
from tm.qbit import Pool
from tm.sse import Hub
from tm.store import Store

__all__ = ["Deps", "Session", "deps_of", "require_csrf", "require_session"]


@dataclass
class Deps:
    """Everything the API is wired to. Held on ``app.state``."""

    store: Store
    auth: tm_auth.Manager
    hub: Hub
    clients: Pool
    config: Config
    version: str = "0.0.0"
    commit: str = "none"
    started: datetime = field(default_factory=datetime.now)
    # Filled in as the remaining packages are ported. A route whose service
    # is still None raises NotImplementedYetError rather than crashing.
    actions: Any = None
    indexer: Any = None
    content: Any = None
    upload: Any = None
    pollers: Any = None
    risk: Any = None
    library: Any = None
    tmdb: Any = None
    # The disk scan; see tm.library.disk.
    disk: Any = None
    # Reads your stats on tracker sites; see tm.sites.worker.
    sites: Any = None
    # Finds held content on other trackers; see tm.crossseed.worker.
    crossseed: Any = None
    # Probes tracker sites and announce hosts; see tm.health.
    health: Any = None

    async def aclose(self) -> None:
        """Release everything this owns, in dependency order.

        Called from the application lifespan rather than from a `finally`
        around `serve()`: a SIGTERM cancels the task running the server, so
        the first `await` in such a finally raises CancelledError and the
        rest of the cleanup silently never happens — which is how the WAL
        ends up un-checkpointed on every restart.
        """
        self.hub.close()
        await self.clients.aclose()
        await self.store.close()
        metrics.up.set(0)
        tm_logging.get("serve").info("stopped")


def deps_of(request: Request) -> Deps:
    deps: Deps = request.app.state.deps
    return deps


async def require_session(request: Request) -> tm_auth.Session:
    """Reject unauthenticated requests."""
    deps = deps_of(request)
    token = request.cookies.get(tm_auth.SESSION_COOKIE, "")
    return await deps.auth.authenticate(token)


async def require_csrf(request: Request) -> None:
    """Enforce the double-submit token on mutating requests.

    The session cookie alone is not enough: it travels on cross-site form
    posts, and the header cannot be set by one.
    """
    deps = deps_of(request)
    deps.auth.check_csrf(
        request.method,
        request.cookies.get(tm_auth.CSRF_COOKIE, ""),
        request.headers.get(tm_auth.CSRF_HEADER, ""),
    )


Session = Annotated[tm_auth.Session, Depends(require_session)]
DepsDep = Annotated[Deps, Depends(deps_of)]
