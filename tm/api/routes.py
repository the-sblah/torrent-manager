"""The HTTP routes.

Read endpoints require a session; writes require a session *and* the CSRF
header. Routes whose backing module is not ported yet raise
``NotImplementedYetError``, which answers 501 with a clear message — an
honest answer beats a 404 that looks like a routing bug.
"""

from __future__ import annotations

import time
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from tm import action as tm_action
from tm import auth as tm_auth
from tm.api.deps import Deps, deps_of, require_csrf, require_session
from tm.api.errors import NotImplementedYetError, ValidationError
from tm.api.params import parse_filter
from tm.indexer import slugify
from tm.models import (
    AUTH_COOKIE,
    AUTH_PASSWORD,
    ENGINE_CUSTOM,
    Instance,
    Policy,
    Recipe,
    RecipeLogin,
    SiteIdentity,
    TorrentRef,
    Tracker,
    TrackerAccount,
    TrackerStats,
)
from tm.qbit import Config as QbitConfig
from tm.sites import PRESETS, USER_AGENT, headers_for
from tm.sites.flaresolverr import FlareSolverr
from tm.sse import parse_last_event_id
from tm.store import DuplicateError, NotFoundError, normalise_host, normalise_site_url

__all__ = ["public", "read", "write"]

DepsDep = Annotated[Deps, Depends(deps_of)]

#: Unauthenticated: liveness and the login form's own endpoints.
public = APIRouter(prefix="/api/v1")
#: Authenticated reads.
read = APIRouter(prefix="/api/v1", dependencies=[Depends(require_session)])
#: Authenticated writes, CSRF-guarded.
write = APIRouter(prefix="/api/v1", dependencies=[Depends(require_session), Depends(require_csrf)])


def reload_pollers(deps: Deps) -> None:
    """Reconcile the poller's workers now rather than at its next tick, so
    an instance edit takes effect immediately."""
    if deps.pollers is not None:
        deps.pollers.reload()


def trigger_risk(deps: Deps) -> None:
    """Re-evaluate risk now, after a policy or attribution change."""
    if deps.risk is not None:
        deps.risk.trigger()


def items(values: list[Any]) -> dict[str, Any]:
    """The list envelope. Never ``null``: the frontend iterates it directly."""
    return {"items": values}


class Body(BaseModel):
    """Request bodies reject unknown fields, so a typo in a client is an
    error rather than a silently ignored option."""

    model_config = ConfigDict(extra="forbid")


# ── Health ───────────────────────────────────────────────────────────────


@public.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@public.get("/readyz")
async def readyz(deps: DepsDep) -> dict[str, Any]:
    await deps.store.fetch_value("SELECT 1")
    return {"status": "ready", "schema": await deps.store.schema_version()}


# ── Auth ─────────────────────────────────────────────────────────────────


class LoginBody(Body):
    # Both default to empty because the Go build decoded into a struct,
    # where a missing field is the zero value and the credential check
    # rejects it. Requiring them here would answer a missing password with
    # 422 instead of 401, which tells an attacker which half was wrong.
    username: str = ""
    password: str = ""


def _set_cookie(
    response: Response, deps: Deps, name: str, value: str, ttl: int, http_only: bool
) -> None:
    response.set_cookie(
        name,
        value,
        max_age=ttl,
        path="/",
        httponly=http_only,
        secure=deps.config.security.cookie_secure,
        samesite=deps.auth.same_site,  # type: ignore[arg-type]
    )


@public.post("/auth/login")
async def login(
    body: LoginBody, request: Request, response: Response, deps: DepsDep
) -> dict[str, Any]:
    ip = tm_auth.client_ip(
        request.client.host if request.client else "",
        request.headers.get("x-forwarded-for", ""),
        deps.config.server.trusted_proxies,
    )
    token, csrf, ttl = await deps.auth.login(
        body.username, body.password, ip, request.headers.get("user-agent", "")
    )
    _set_cookie(response, deps, tm_auth.SESSION_COOKIE, token, ttl, http_only=True)
    # The CSRF cookie is deliberately readable by scripts: the double-submit
    # pattern needs the page to echo it back in a header.
    _set_cookie(response, deps, tm_auth.CSRF_COOKIE, csrf, ttl, http_only=False)
    return {"status": "ok"}


@public.post("/auth/logout")
async def logout(request: Request, response: Response, deps: DepsDep) -> dict[str, str]:
    await deps.auth.logout(request.cookies.get(tm_auth.SESSION_COOKIE, ""))
    for name in (tm_auth.SESSION_COOKIE, tm_auth.CSRF_COOKIE):
        response.delete_cookie(name, path="/")
    return {"status": "ok"}


@public.get("/auth/session")
async def session(request: Request, deps: DepsDep) -> dict[str, Any]:
    live = await deps.auth.authenticate(request.cookies.get(tm_auth.SESSION_COOKIE, ""))
    return {"username": live.username, "expires_at": live.expires_at}


@public.get("/auth/status")
async def auth_status(deps: DepsDep) -> dict[str, Any]:
    """Whether an account exists, so the UI can show a setup prompt rather
    than a login form nothing can satisfy.

    login.html tests `account_configured === false`, so the key has to be
    exactly that: under any other name the check reads undefined, which is
    not false, and a fresh install shows a form no password can satisfy.
    """
    return {
        "account_configured": await deps.store.has_user(),
        "hint": "run: tm user set-password",
    }


class PasswordBody(Body):
    current: str
    next: str


@write.post("/auth/password")
async def change_password(body: PasswordBody, deps: DepsDep) -> dict[str, bool]:
    await deps.auth.change_password(body.current, body.next)
    return {"ok": True}


# ── Torrents ─────────────────────────────────────────────────────────────


@read.get("/torrents")
async def list_torrents(request: Request, deps: DepsDep) -> dict[str, Any]:
    page = await deps.store.query_torrents(parse_filter(request.query_params))
    return {
        "items": [t.model_dump() for t in page.items],
        # Omitted when empty, as in the Go envelope. The audit listing
        # beside it always sends the key; that inconsistency is reproduced
        # rather than tidied, so the two builds diff clean.
        **({"next_cursor": page.next_cursor} if page.next_cursor else {}),
        "total": page.total,
        "revision": page.revision,
    }


def mask_announce(raw: str) -> str:
    """Keep an announce URL recognisable while removing the passkey
    embedded in its path or query.

    Leaking one in a screenshot is enough to get an account banned, so only
    the scheme and host leave this process.
    """
    scheme, sep, rest = raw.partition("://")
    if not sep:
        return "<redacted>"
    host = rest.split("/", 1)[0]
    return f"{scheme}://{host}/<passkey>/announce"


@read.get("/torrents/{instance}/{torrent_hash}")
async def get_torrent(instance: int, torrent_hash: str, deps: DepsDep) -> dict[str, Any]:
    """The torrent's own fields at the top level, as the drawer reads them,
    plus its announce list and the instances holding the same infohash."""
    torrent = await deps.store.get_torrent(TorrentRef(instance=instance, hash=torrent_hash))
    announces = await deps.store.torrent_trackers(torrent.ref)
    also_on = await deps.store.cross_seed_instances(torrent.hash)

    out = torrent.model_dump()
    out["trackers"] = [{**a.model_dump(), "url": mask_announce(a.url)} for a in announces]
    if also_on:
        out["also_on"] = also_on
    return out


class NoteBody(Body):
    body: str = ""


@write.put("/torrents/{instance}/{torrent_hash}/note")
async def set_note(
    instance: int, torrent_hash: str, body: NoteBody, deps: DepsDep
) -> dict[str, bool]:
    ref = TorrentRef(instance=instance, hash=torrent_hash)
    await deps.store.get_torrent(ref)  # 404 before writing an orphan note
    await deps.store.set_note(ref, body.body)
    return {"ok": True}


@read.get("/torrents/{instance}/{torrent_hash}/files")
async def torrent_files(instance: int, torrent_hash: str, deps: DepsDep) -> dict[str, Any]:
    client = await _client_for(deps, instance)
    return items(await client.files(torrent_hash))


@read.get("/torrents/{instance}/{torrent_hash}/peers")
async def torrent_peers(instance: int, torrent_hash: str, deps: DepsDep) -> dict[str, Any]:
    client = await _client_for(deps, instance)
    return await client.peers(torrent_hash)


async def _client_for(deps: Deps, instance_id: int) -> Any:
    instance = await deps.store.get_instance(instance_id)
    if instance.undecryptable:
        raise ValidationError(
            f"instance {instance.name!r} has an unreadable password; re-enter it in settings"
        )
    return await deps.clients.get(
        instance.id,
        QbitConfig(
            base_url=instance.base_url,
            username=instance.username,
            password=instance.password,
            tls_skip_verify=instance.tls_skip_verify,
            timeout=deps.config.poll.timeout.total_seconds(),
        ),
    )


# ── Instances ────────────────────────────────────────────────────────────


class InstanceBody(Body):
    name: str
    base_url: str
    username: str = ""
    password: str = ""
    enabled: bool = True
    poll_interval: int = Field(default=0, ge=0)
    allowed_paths: list[str] = []
    tls_skip_verify: bool = False


@read.get("/instances")
async def list_instances(deps: DepsDep) -> dict[str, Any]:
    return items([i.model_dump() for i in await deps.store.list_instances()])


@write.post("/instances", status_code=201)
async def create_instance(body: InstanceBody, deps: DepsDep) -> dict[str, Any]:
    created = await deps.store.create_instance(Instance(**body.model_dump()))
    reload_pollers(deps)
    return created.model_dump()


@write.put("/instances/{instance_id}")
async def update_instance(instance_id: int, body: InstanceBody, deps: DepsDep) -> dict[str, Any]:
    existing = await deps.store.get_instance(instance_id)
    updated = Instance(id=existing.id, **body.model_dump())
    await deps.store.update_instance(updated)
    await deps.clients.drop(instance_id)
    reload_pollers(deps)
    return (await deps.store.get_instance(instance_id)).model_dump()


@write.delete("/instances/{instance_id}")
async def delete_instance(instance_id: int, request: Request, deps: DepsDep) -> dict[str, bool]:
    purge = (request.query_params.get("purge_history") or "").lower() in ("1", "true", "yes")
    await deps.store.delete_instance(instance_id, purge_history=purge)
    await deps.clients.drop(instance_id)
    reload_pollers(deps)
    return {"ok": True}


@write.post("/instances/{instance_id}/test")
async def test_instance(instance_id: int, deps: DepsDep) -> dict[str, Any]:
    """Prove the credentials work for reads, not just for login."""
    client = await _client_for(deps, instance_id)
    await client.login()
    count = await client.torrent_count()
    api_version, app_version = client.versions
    return {"ok": True, "torrents": count, "api_version": api_version, "app_version": app_version}


@read.get("/instances/{instance_id}/preferences")
async def instance_preferences(instance_id: int, deps: DepsDep) -> dict[str, Any]:
    """The save paths, categories and tags the add dialog offers.

    Composed from three qBittorrent calls; the raw preferences payload has
    no categories in it.
    """
    instance = await deps.store.get_instance(instance_id)
    client = await _client_for(deps, instance_id)
    preferences = await client.preferences()
    return {
        "save_path": preferences.get("save_path", ""),
        "categories": await client.categories(),
        "tags": await client.tags(),
        "allowed_paths": instance.allowed_paths,
    }


# ── Trackers ─────────────────────────────────────────────────────────────


class TrackerBody(Body):
    # Derived from the name when left out.
    slug: str = ""
    name: str
    site_url: str = ""
    hosts: list[str] = []


@read.get("/trackers")
async def list_trackers(deps: DepsDep) -> dict[str, Any]:
    return items([t.model_dump() for t in await deps.store.list_trackers()])


@read.get("/coverage")
async def coverage(deps: DepsDep) -> dict[str, Any]:
    """The library counted by content, and which trackers carry it."""
    return (await deps.store.coverage()).as_json()


IDLE_WINDOWS = {"14d": 14, "30d": 30, "90d": 90}


@read.get("/idle")
async def idle(request: Request, deps: DepsDep) -> dict[str, Any]:
    """Contents that uploaded under 1% of their size over the window."""
    key = request.query_params.get("window") or "14d"
    if key not in IDLE_WINDOWS:
        raise ValidationError(f"window must be one of {', '.join(IDLE_WINDOWS)}")
    window = IDLE_WINDOWS[key] * 86400
    contents, measured, measured_size = await deps.store.idle_contents(window)
    first = await deps.store.daily_history_since()
    return {
        "window": key,
        "window_seconds": window,
        "history_days": max(0, (int(time.time()) - first) // 86400) if first else 0,
        "contents": measured,
        "size": measured_size,
        "idle": len(contents),
        "idle_size": sum(c.size for c in contents),
        "items": [c.as_json() for c in contents],
    }


@write.post("/trackers", status_code=201)
async def create_tracker(body: TrackerBody, deps: DepsDep) -> dict[str, Any]:
    slug = slugify(body.slug or body.name)
    if not slug or not body.name.strip():
        raise ValidationError("a tracker needs a name")
    try:
        await deps.store.get_tracker(slug)
    except NotFoundError:
        pass
    else:
        # Creating is not editing: an existing tracker is changed with PUT.
        raise DuplicateError(f"a tracker {slug!r} already exists")
    tracker_id = await deps.store.upsert_tracker(
        Tracker(slug=slug, name=body.name.strip(), site_url=body.site_url)
    )
    for host in body.hosts:
        if host.strip():
            await deps.store.add_tracker_host(tracker_id, host)
    return (await deps.store.get_tracker(slug)).model_dump()


@write.put("/trackers/{slug}")
async def update_tracker(slug: str, body: TrackerBody, deps: DepsDep) -> dict[str, Any]:
    existing = await deps.store.get_tracker(slug)
    if not body.name.strip():
        raise ValidationError("a tracker needs a name")
    tracker_id = await deps.store.upsert_tracker(
        Tracker(
            slug=existing.slug,
            name=body.name.strip(),
            site_url=body.site_url,
            # Kept: an edit here must not unlink it from Prowlarr.
            prowlarr_id=existing.prowlarr_id,
            prowlarr_synced=existing.prowlarr_synced,
        )
    )
    for host in body.hosts:
        if host.strip():
            await deps.store.add_tracker_host(tracker_id, host)
    return (await deps.store.get_tracker(slug)).model_dump()


@write.delete("/trackers/{slug}")
async def delete_tracker(slug: str, deps: DepsDep) -> dict[str, bool]:
    await deps.store.delete_tracker(slug)
    return {"ok": True}


class PolicyBody(Body):
    min_seed_time: int | None = None
    min_ratio: float | None = None
    hnr_window: int | None = None
    target_ratio: float | None = None
    max_active: int | None = None
    require_both: bool = False
    notes: str = ""


class RetiredBody(Body):
    retired: bool


@write.put("/trackers/{slug}/retired")
async def set_retired(slug: str, body: RetiredBody, deps: DepsDep) -> dict[str, Any]:
    """A retired tracker is gone for good: its torrents are no live copy."""
    tracker = await deps.store.get_tracker(slug)
    await deps.store.set_tracker_retired(tracker.id, body.retired)
    return (await deps.store.get_tracker(slug)).model_dump()


@write.put("/trackers/{slug}/policy")
async def set_policy(slug: str, body: PolicyBody, deps: DepsDep) -> dict[str, Any]:
    tracker = await deps.store.get_tracker(slug)
    await deps.store.set_policy(tracker.id, Policy(**body.model_dump()))
    trigger_risk(deps)
    return (await deps.store.get_tracker(slug)).model_dump()


@read.get("/trackers/health")
async def tracker_health(deps: DepsDep) -> dict[str, Any]:
    """Whether each tracker's site and announce hosts answered, lately."""
    enabled = deps.health is not None and deps.health.enabled
    trackers = await deps.store.tracker_health(int(time.time()))
    return {"enabled": enabled, **items([t.model_dump() for t in trackers])}


@write.post("/trackers/health/run")
async def run_tracker_health(deps: DepsDep) -> dict[str, bool]:
    """Probe now rather than at the next tick."""
    if deps.health is None or not deps.health.enabled:
        raise ValidationError("tracker probes are off; see health.interval")
    deps.health.trigger()
    return {"ok": True}


@read.get("/trackers/unattributed")
async def unattributed(deps: DepsDep) -> dict[str, Any]:
    return items(
        [{"host": h.host, "torrents": h.torrents} for h in await deps.store.unattributed_hosts()]
    )


# After /trackers/unattributed, which it would otherwise swallow.
@read.get("/trackers/{slug}")
async def get_tracker(slug: str, deps: DepsDep) -> dict[str, Any]:
    return (await deps.store.get_tracker(slug)).model_dump()


@read.get("/trackers/{slug}/categories")
async def tracker_categories(slug: str, deps: DepsDep) -> dict[str, Any]:
    tracker = await deps.store.get_tracker(slug)
    return items([c.model_dump() for c in await deps.store.categories(tracker.id)])


@read.get("/trackers/{slug}/usage")
async def tracker_usage(slug: str, deps: DepsDep) -> dict[str, Any]:
    """What you actually hold on this tracker, by qBittorrent category.

    The aggregate lives in the store because it groups in SQL; paging a
    thousand torrents back to count them here would be both slower and
    wrong past the limit. The empty category keeps its empty name — the
    panel supplies its own "(no category)" label.
    """
    tracker = await deps.store.get_tracker(slug)
    return items([u.as_json() for u in await deps.store.tracker_usage(tracker.id)])


class HostBody(Body):
    host: str


@write.post("/trackers/{slug}/hosts")
async def add_host(slug: str, body: HostBody, deps: DepsDep) -> dict[str, bool]:
    tracker = await deps.store.get_tracker(slug)
    await deps.store.add_tracker_host(tracker.id, body.host)
    # Assigning a host re-attributes torrents, which changes which policy
    # applies to them.
    trigger_risk(deps)
    return {"ok": True}


@write.delete("/trackers/{slug}/hosts/{host}")
async def remove_host(slug: str, host: str, deps: DepsDep) -> dict[str, bool]:
    tracker = await deps.store.get_tracker(slug)
    if normalise_host(host) not in tracker.hosts:
        raise NotFoundError(f"{host!r} is not a host of {slug!r}")
    await deps.store.remove_tracker_host(host)
    return {"ok": True}


# ── How tm presents itself to tracker sites ──────────────────────────────


@read.get("/site-identity")
async def get_site_identity(deps: DepsDep) -> dict[str, Any]:
    """The User-Agent and Accept-Language sent to tracker sites; an empty
    User-Agent is tm's own, given as ``default_user_agent``."""
    return _identity_json(await deps.store.site_identity())


def _identity_json(identity: SiteIdentity) -> dict[str, Any]:
    """The identity, tm's own User-Agent, and — as they go out, in order —
    the headers the first request to a site carries."""
    return {
        **identity.model_dump(),
        "default_user_agent": USER_AGENT,
        "presets": PRESETS,
        "headers": [[name, value] for name, value in headers_for(identity).items()],
    }


class SiteIdentityBody(Body):
    user_agent: str = ""
    accept_language: str = ""
    # One "Name: value" per line, added last.
    extra_headers: str = ""


@write.put("/site-identity")
async def set_site_identity(body: SiteIdentityBody, deps: DepsDep) -> dict[str, Any]:
    return _identity_json(await deps.store.set_site_identity(SiteIdentity(**body.model_dump())))


@read.get("/site-stats")
async def all_site_stats(deps: DepsDep, days: int = 90) -> dict[str, Any]:
    """Every tracker's readings over the last ``days``, oldest first, for
    the homepage's ratio charts. Trackers with no reading are left out."""
    since = int(time.time()) - max(1, min(days, 3650)) * 86400
    return items(
        [
            {"slug": slug, "name": name, "readings": [r.model_dump() for r in readings]}
            for slug, name, readings in await deps.store.site_stats_since(since)
        ]
    )


@read.get("/flaresolverr")
async def get_flaresolverr(deps: DepsDep) -> dict[str, str]:
    """Where FlareSolverr answers, for trackers behind a bot check; '' unset."""
    return {"url": await deps.store.flaresolverr_url()}


class FlareSolverrBody(Body):
    url: str = ""


@write.put("/flaresolverr")
async def set_flaresolverr(body: FlareSolverrBody, deps: DepsDep) -> dict[str, str]:
    return {"url": await deps.store.set_flaresolverr_url(body.url)}


@write.post("/flaresolverr/test")
async def test_flaresolverr(body: FlareSolverrBody, deps: DepsDep) -> dict[str, str]:
    """Whether a FlareSolverr answers there: the given address, or the
    stored one. A 502 says why not."""
    url = normalise_site_url(body.url) if body.url.strip() else await deps.store.flaresolverr_url()
    if not url:
        raise ValidationError("no FlareSolverr address to test")
    solver = FlareSolverr(url)
    try:
        return {"url": url, "version": await solver.version()}
    finally:
        await solver.aclose()


# ── Your account on the tracker's site ───────────────────────────────────


@read.get("/trackers/{slug}/account")
async def get_account(slug: str, deps: DepsDep) -> dict[str, Any]:
    """Where and how tm logs in; the secret itself is never returned."""
    tracker = await deps.store.get_tracker(slug)
    return (await deps.store.get_tracker_account(tracker.id)).model_dump()


class AccountBody(Body):
    engine: str
    base_url: str
    auth: str
    username: str = ""
    # The API key, password or cookie; empty keeps the stored one.
    secret: str = ""
    enabled: bool = True
    via_flaresolverr: bool = False
    # The custom engine's recipe, built in the workbench.
    recipe: Recipe | None = None


@write.put("/trackers/{slug}/account")
async def set_account(slug: str, body: AccountBody, deps: DepsDep) -> dict[str, Any]:
    tracker = await deps.store.get_tracker(slug)
    account = await deps.store.set_tracker_account(
        tracker.id,
        engine=body.engine,
        base_url=body.base_url,
        auth=body.auth,
        username=body.username,
        secret_value=body.secret or None,
        enabled=body.enabled,
        via_flaresolverr=body.via_flaresolverr,
        recipe=body.recipe,
    )
    return account.model_dump()


@write.delete("/trackers/{slug}/account")
async def delete_account(slug: str, deps: DepsDep) -> dict[str, bool]:
    tracker = await deps.store.get_tracker(slug)
    await deps.store.delete_tracker_account(tracker.id)
    return {"ok": True}


@read.get("/trackers/{slug}/account/identity")
async def get_account_identity(slug: str, deps: DepsDep) -> dict[str, Any]:
    """The identity the tracker's site is shown — its own (``own``) or
    the common one — and the headers that go out with it."""
    tracker = await deps.store.get_tracker(slug)
    account = await deps.store.get_tracker_account(tracker.id)
    return {
        "own": account.identity is not None,
        **_identity_json(await deps.store.identity_for(account)),
    }


class AccountIdentityBody(SiteIdentityBody):
    # False goes back to the common identity; the rest is then ignored.
    own: bool = True


@write.put("/trackers/{slug}/account/identity")
async def set_account_identity(
    slug: str, body: AccountIdentityBody, deps: DepsDep
) -> dict[str, Any]:
    tracker = await deps.store.get_tracker(slug)
    identity = SiteIdentity(**body.model_dump(exclude={"own"})) if body.own else None
    account = await deps.store.set_account_identity(tracker.id, identity)
    return {
        "own": account.identity is not None,
        **_identity_json(await deps.store.identity_for(account)),
    }


# ── The workbench: building a recipe by trying it ────────────────────────


class BenchBody(Body):
    """The account as the form holds it, saved or not: the site, the way
    in, and the secret — empty to use the stored one."""

    base_url: str
    auth: str = AUTH_PASSWORD
    username: str = ""
    secret: str = ""
    via_flaresolverr: bool = False
    # Text only a logged-in page has.
    logged_in: str = "logout"


class BenchPageBody(BenchBody):
    url: str
    # With the workbench's login (or the cookie), or as a stranger.
    session: bool = True


class BenchLoginBody(BenchBody):
    login: RecipeLogin


class BenchExplainBody(BenchBody):
    recipe: Recipe


async def _bench(
    deps: Deps, slug: str, body: BenchBody, *, secret_needed: bool
) -> tuple[int, TrackerAccount]:
    if deps.sites is None:
        raise NotImplementedYetError("reading tracker sites is not running")
    if body.auth not in (AUTH_PASSWORD, AUTH_COOKIE):
        raise ValidationError("a recipe logs in with a password or a cookie")
    tracker = await deps.store.get_tracker(slug)
    secret = body.secret
    try:
        stored = await deps.store.get_tracker_account(tracker.id, open_secrets=True)
    except NotFoundError:
        stored = None
    if not secret and stored is not None and stored.auth == body.auth:
        secret = stored.secret
    if secret_needed and not secret:
        raise ValidationError(
            f"the {'cookie' if body.auth == AUTH_COOKIE else 'password'} is needed"
        )
    return tracker.id, TrackerAccount(
        engine=ENGINE_CUSTOM,
        base_url=normalise_site_url(body.base_url),
        auth=body.auth,
        username=body.username.strip(),
        secret=secret,
        via_flaresolverr=body.via_flaresolverr,
        identity=stored.identity if stored is not None else None,
    )


@write.post("/trackers/{slug}/workbench/page")
async def bench_page(slug: str, body: BenchPageBody, deps: DepsDep) -> dict[str, Any]:
    """Load a page and say what tm sees: where it landed, logged in or not,
    its forms, the label/value pairs on it. Long tokens are masked."""
    tracker_id, account = await _bench(
        deps, slug, body, secret_needed=body.session and body.auth == AUTH_COOKIE
    )
    return await deps.sites.workbench.page(
        tracker_id, account, body.url.strip(), body.logged_in, logged_in=body.session
    )


@write.post("/trackers/{slug}/workbench/login")
async def bench_login(slug: str, body: BenchLoginBody, deps: DepsDep) -> dict[str, Any]:
    """Try a login as the recipe would; its cookies are kept, half an hour,
    for the pages tried after it."""
    tracker_id, account = await _bench(deps, slug, body, secret_needed=True)
    return await deps.sites.workbench.login(tracker_id, account, body.login, body.logged_in)


@write.post("/trackers/{slug}/workbench/explain")
async def bench_explain(slug: str, body: BenchExplainBody, deps: DepsDep) -> dict[str, Any]:
    """Run the whole recipe afresh and say what each page and figure did."""
    _, account = await _bench(deps, slug, body, secret_needed=True)
    return await deps.sites.workbench.explain(account, body.recipe)


@write.post("/trackers/{slug}/account/refresh")
async def refresh_account(slug: str, deps: DepsDep) -> dict[str, Any]:
    """Log in and read the stats now. A site that refuses is a 502 whose
    message says why and what to do."""
    if deps.sites is None:
        raise NotImplementedYetError("reading tracker sites is not running")
    tracker = await deps.store.get_tracker(slug)
    return (await deps.sites.refresh(tracker.id)).model_dump()


# ── Downloading from the site ────────────────────────────────────────────


class LookupBody(Body):
    # The id on the site, or the torrent's address there.
    torrent: str


@write.post("/trackers/{slug}/download/lookup")
async def lookup_torrent(slug: str, body: LookupBody, deps: DepsDep) -> dict[str, Any]:
    """Download a torrent from the site with your account and describe it.
    The file stays on the server, under the returned token, for the Add:
    its announce URL carries your passkey."""
    if deps.sites is None:
        raise NotImplementedYetError("reading tracker sites is not running")
    tracker = await deps.store.get_tracker(slug)
    fetched = await deps.sites.fetch_torrent(tracker.id, body.torrent)
    held = await deps.store.holders(fetched.infohash)
    return {**fetched.as_json(), "held": [{"instance": i, "name": n} for i, n in held]}


class DownloadBody(Body):
    token: str
    instance: int
    category: str = ""
    tags: list[str] = []
    save_path: str = ""
    paused: bool = False


@write.post("/trackers/{slug}/download")
async def download_torrent(slug: str, body: DownloadBody, deps: DepsDep) -> dict[str, Any]:
    """Add a looked-up torrent to an instance."""
    if deps.sites is None or deps.actions is None:
        raise NotImplementedYetError("adding torrents is not available in this process")
    tracker = await deps.store.get_tracker(slug)
    fetched = deps.sites.take(body.token, tracker.id)
    result = await deps.actions.add(
        tm_action.AddRequest(
            instance=body.instance,
            sources=[tm_action.AddSource(name=fetched.name, data=fetched.data)],
            category=body.category.strip(),
            tags=[t.strip() for t in body.tags if t.strip()],
            save_path=body.save_path.strip(),
            paused=body.paused,
            actor="ui",
            origin=f"tracker:{slug}#{fetched.torrent_id}",
        )
    )
    return result.as_json()


@read.get("/trackers/{slug}/stats")
async def site_stats(slug: str, deps: DepsDep, limit: int = 365) -> dict[str, Any]:
    """Every reading from the site, newest first."""
    tracker = await deps.store.get_tracker(slug)
    history = await deps.store.site_stats_history(tracker.id, max(1, min(limit, 5000)))
    return items([s.model_dump() for s in history])


class ManualStatsBody(Body):
    # Unix seconds; 0 means now.
    at: int = 0
    ratio: float | None = None
    uploaded: int | None = None
    downloaded: int | None = None
    required_ratio: float | None = None


@write.post("/trackers/{slug}/stats")
async def record_manual_stats(slug: str, body: ManualStatsBody, deps: DepsDep) -> dict[str, Any]:
    """A reading typed in by hand, for a site tm cannot read itself. The
    ratio may be given, or computed from uploaded and downloaded."""
    tracker = await deps.store.get_tracker(slug)
    for name in ("ratio", "uploaded", "downloaded", "required_ratio"):
        value = getattr(body, name)
        if value is not None and value < 0:
            raise ValidationError(f"{name} cannot be negative")
    ratio = body.ratio
    if ratio is None and body.uploaded is not None and body.downloaded:
        ratio = round(body.uploaded / body.downloaded, 3)
    if ratio is None:
        raise ValidationError("give a ratio, or uploaded and downloaded")
    if body.at > int(time.time()) + 86400:
        raise ValidationError("a reading cannot be in the future")
    stats = TrackerStats(
        at=body.at,
        ratio=ratio,
        uploaded=body.uploaded,
        downloaded=body.downloaded,
        required_ratio=body.required_ratio,
    )
    saved = await deps.store.record_site_stats(tracker.id, stats, from_site=False)
    return saved.model_dump()


# ── Which library subcategories a tracker takes ──────────────────────────


@read.get("/trackers/{slug}/subcategories")
async def tracker_subcategories(slug: str, deps: DepsDep) -> dict[str, Any]:
    """Every library subcategory with this tracker's answer: allowed,
    ignored, or unset (not counted)."""
    tracker = await deps.store.get_tracker(slug)
    return items([s.model_dump() for s in await deps.store.tracker_subcategories(tracker.id)])


class SubcategoryStatesBody(Body):
    # Subcategory id → allowed | ignored | unset. Ids left out keep theirs.
    states: dict[int, str]


@write.put("/trackers/{slug}/subcategories")
async def set_tracker_subcategories(
    slug: str, body: SubcategoryStatesBody, deps: DepsDep
) -> dict[str, Any]:
    tracker = await deps.store.get_tracker(slug)
    updated = await deps.store.set_tracker_subcategories(tracker.id, body.states)
    return items([s.model_dump() for s in updated])


# ── Stats ────────────────────────────────────────────────────────────────


@read.get("/stats")
async def stats(request: Request, deps: DepsDep) -> dict[str, Any]:
    """The header summary, plus the per-scope series the charts use.

    The summary is nested under `stats` because that is what the header
    reads; returning it flat renders nothing and reports no error.
    """
    from tm.api.features import range_seconds

    range_key = request.query_params.get("range") or "24h"
    window = range_seconds(range_key)
    since = int(time.time()) - window

    return {
        "stats": (await deps.store.stats()).as_json(),
        "instances": [p.as_json() for p in await deps.store.rollups("instance", since)],
        "trackers": [p.as_json() for p in await deps.store.rollups("tracker", since)],
    }


# ── Events ───────────────────────────────────────────────────────────────


@read.get("/events")
async def events(request: Request, deps: DepsDep) -> StreamingResponse:
    """The SSE stream. Filters travel as ordinary query parameters, so a
    subscription is the same shape as the list request beside it."""
    f = parse_filter(request.query_params)
    last_id = parse_last_event_id(request.headers.get("last-event-id", ""))
    return StreamingResponse(
        deps.hub.stream(f, last_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            # nginx buffers text/event-stream by default, which turns a live
            # feed into a page that updates every few minutes.
            "X-Accel-Buffering": "no",
        },
    )
