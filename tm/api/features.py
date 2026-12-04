"""The routes that need the service layer: actions, search, Prowlarr,
content groups, prepared uploads, history and the overview."""

from __future__ import annotations

import platform
import time
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, Response
from pydantic import Field
from starlette.datastructures import UploadFile

from tm import action as tm_action
from tm import indexer as tm_indexer
from tm import upload as tm_upload
from tm.api.deps import Deps, deps_of, require_csrf, require_session
from tm.api.errors import NotImplementedYetError, ValidationError
from tm.api.routes import Body
from tm.models import INSTANCE_OK, ContentDraft, TorrentRef, Tracker, UploadTemplate
from tm.qbit import Limits
from tm.store import GroupFilter, NotFoundError, ProwlarrConfig, RollupPoint

__all__ = ["read", "write"]

DepsDep = Annotated[Deps, Depends(deps_of)]

read = APIRouter(prefix="/api/v1", dependencies=[Depends(require_session)])
write = APIRouter(prefix="/api/v1", dependencies=[Depends(require_session), Depends(require_csrf)])


def _need(service: Any, what: str) -> Any:
    if service is None:
        raise NotImplementedYetError(f"{what} is not available in this build")
    return service


# ── Actions ──────────────────────────────────────────────────────────────


class RefBody(Body):
    instance: int
    hash: str


class ParamsBody(Body):
    category: str = ""
    tags: list[str] = Field(default_factory=list)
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


class ActionBody(Body):
    action: str
    targets: list[RefBody]
    params: ParamsBody = Field(default_factory=ParamsBody)


#: A .torrent bigger than this is not one anybody means to upload.
MAX_TORRENT_BYTES = 20 * 1024 * 1024


def _flag(value: Any) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "on", "yes")


def _number(form: Any, key: str, kind: type) -> Any:
    raw = str(form.get(key) or "").strip()
    if not raw:
        return None
    try:
        return kind(raw)
    except ValueError as err:
        raise ValidationError(f"{key}: {raw!r} is not a number") from err


@write.post("/torrents")
async def add_torrents(request: Request, deps: DepsDep) -> dict[str, Any]:
    """Add .torrent files, magnets, or releases from a recent Prowlarr
    search to one instance. multipart/form-data, so files and fields travel
    together. Each source is reported: added, already there, or failed."""
    dispatcher: tm_action.Dispatcher = _need(deps.actions, "the action dispatcher")
    # Uploads spool to temporary files: read what is needed, then close.
    async with request.form() as form:
        instance = _number(form, "instance", int)
        add = tm_action.AddRequest(
            instance=instance or 0,
            sources=[],
            category=str(form.get("category") or "").strip(),
            tags=[t.strip() for t in str(form.get("tags") or "").split(",") if t.strip()],
            save_path=str(form.get("save_path") or "").strip(),
            # Absent: the instance's own default. The Add dialog always says.
            paused=_flag(form.get("paused")) if form.get("paused") is not None else None,
            skip_checking=_flag(form.get("skip_checking")),
            sequential_dl=_flag(form.get("seq_download")),
            first_last_piece=_flag(form.get("first_last_piece")),
            limits=Limits(
                upload_bytes=_number(form, "upload_limit", int),
                download_bytes=_number(form, "download_limit", int),
                ratio=_number(form, "ratio_limit", float),
                seeding_time=_number(form, "seeding_time_limit", int),
            ),
            actor="ui",
        )
        uploads = [u for u in form.getlist("file") if isinstance(u, UploadFile)]
        files = [
            (u.filename or "upload.torrent", await u.read(MAX_TORRENT_BYTES + 1)) for u in uploads
        ]
        magnets = [m.strip() for m in form.getlist("magnet") if isinstance(m, str) and m.strip()]
        guids = [g for g in form.getlist("release_guid") if isinstance(g, str) and g]
    if not instance:
        raise ValidationError("instance is required")

    sources: list[tm_action.AddSource] = []
    failed: list[dict[str, str]] = []
    for name, data in files:
        if len(data) > MAX_TORRENT_BYTES:
            failed.append({"source": name, "error": "larger than any .torrent should be"})
            continue
        sources.append(tm_action.AddSource(name=name, data=data))
    for magnet in magnets:
        sources.append(tm_action.AddSource(name=magnet[:80], magnet=magnet))
    for guid in guids:
        indexer = _need(deps.indexer, "Prowlarr")
        release = indexer.release(guid)
        if release is None:
            failed.append({"source": guid, "error": "the search result expired: search again"})
            continue
        # Fetched here: the download URL carries a passkey and never
        # reaches the browser.
        if release.download_url:
            try:
                data = await indexer.download(release)
            except Exception as err:
                failed.append({"source": release.title, "error": f"downloading it: {err}"})
                continue
            sources.append(tm_action.AddSource(name=release.title, data=data))
        elif release.magnet_url:
            sources.append(tm_action.AddSource(name=release.title, magnet=release.magnet_url))
    if not sources and not failed:
        raise ValidationError("nothing to add: give a file, a magnet or a release")

    result = tm_action.AddResult()
    if sources:
        add.sources = sources
        add.origin = "prowlarr" if guids else "upload"
        result = await dispatcher.add(add)
    result.failed = failed + result.failed
    return result.as_json()


@write.post("/torrents/actions")
async def torrent_actions(body: ActionBody, deps: DepsDep) -> dict[str, Any]:
    dispatcher: tm_action.Dispatcher = _need(deps.actions, "the action dispatcher")
    request = tm_action.Request(
        action=body.action,
        targets=[TorrentRef(instance=t.instance, hash=t.hash) for t in body.targets],
        params=tm_action.Params(**body.params.model_dump()),
        actor="ui",
    )
    return (await dispatcher.do(request)).as_json()


class PreflightBody(Body):
    targets: list[RefBody]


@write.post("/torrents/preflight")
async def torrent_preflight(body: PreflightBody, deps: DepsDep) -> dict[str, Any]:
    """What an action is about to affect, so a confirmation can name the
    blast radius rather than asking "are you sure?"."""
    dispatcher: tm_action.Dispatcher = _need(deps.actions, "the action dispatcher")
    refs = [TorrentRef(instance=t.instance, hash=t.hash) for t in body.targets]
    return (await dispatcher.inspect(refs)).as_json()


# ── History ──────────────────────────────────────────────────────────────


@read.get("/torrents/{instance}/{torrent_hash}/history")
async def torrent_history(
    instance: int, torrent_hash: str, request: Request, deps: DepsDep
) -> dict[str, Any]:
    ref = TorrentRef(instance=instance, hash=torrent_hash)
    await deps.store.get_torrent(ref)
    # The drawer asks by range name and falls back to {samples: []}, so the
    # key is `samples`, not the usual `items` envelope.
    range_key = request.query_params.get("range") or "7d"
    window = range_seconds(range_key)
    samples = await deps.store.samples(ref, int(time.time()) - window)
    return {"samples": [s.model_dump(by_alias=True) for s in samples]}


# ── Overview ─────────────────────────────────────────────────────────────

#: The ranges the dashboard offers, mirrored in overview.js's RANGES.
#: The API is not limited to these — see `range_seconds`, which parses any
#: count and unit. This is what the buttons send, not what is accepted.
RANGES = {"24h": 24 * 3600, "7d": 7 * 86400, "30d": 30 * 86400}

#: Seconds per unit. A month is deliberately absent: its length depends on
#: which month, and a rollup window that changes size is not a window.
_RANGE_UNITS = {"h": 3600, "d": 86400, "w": 604800}


def range_seconds(raw: str) -> int:
    """Turn a range parameter like ``7d`` or ``4w`` into a span in seconds.

    Any positive count and a unit of h, d or w is accepted, not just the
    three the dashboard offers: `tm` and anything scripting the API can ask
    for `72h` or `12w`, and the Go build did.
    """
    if not raw:
        raw = "24h"
    try:
        count = int(raw[:-1])
    except ValueError:
        count = 0
    if count <= 0:
        raise ValidationError("range must look like 24h, 7d or 4w")
    unit = _RANGE_UNITS.get(raw[-1])
    if unit is None:
        raise ValidationError("range unit must be h, d or w")
    return count * unit


def tracker_upload_series(
    trackers: list[Tracker], points: list[RollupPoint]
) -> list[dict[str, Any]]:
    """Group tracker rollups into one named series per tracker.

    Tracker ids stay internal, so each series carries the slug and name the
    UI shows. Only the cumulative upload travels: it is all the chart reads.
    """
    by_id = {k.id: k for k in trackers}
    grouped: dict[int, list[dict[str, int]]] = {}
    for p in points:
        if p.scope_id in by_id:
            grouped.setdefault(p.scope_id, []).append({"t": p.hour, "uploaded": p.uploaded})
    return [
        {"slug": by_id[i].slug, "name": by_id[i].name, "points": pts} for i, pts in grouped.items()
    ]


@read.get("/overview")
async def overview(request: Request, deps: DepsDep) -> dict[str, Any]:
    """The dashboard in one request: process facts, totals, polling health,
    and the throughput series for the selected range.

    The instance and tracker lists are deliberately *not* repeated here —
    the UI already holds them for its filter controls.
    """
    now = int(time.time())
    range_key = request.query_params.get("range") or "24h"
    window = range_seconds(range_key)
    since = now - window

    totals = await deps.store.stats()
    schema = await deps.store.schema_status()
    instances = await deps.store.list_instances()
    trackers = await deps.store.list_trackers()
    activity = await deps.store.audit_summary(since)
    series = await deps.store.hourly_totals("instance", since)
    tracker_points = await deps.store.rollups("tracker", since)

    poll = {
        "interval_seconds": int(deps.config.poll.interval.total_seconds()),
        "tracker_refresh_seconds": int(deps.config.poll.tracker_refresh.total_seconds()),
        "instances_configured": len(instances),
        "instances_enabled": 0,
        "instances_ok": 0,
        # How long ago the least recently polled enabled instance last
        # succeeded. It is the one number that says "polling has quietly
        # stopped" without reading a table. -1 means "never polled at all",
        # which is the stalest possible answer.
        "stalest_success_age_seconds": 0,
    }
    for instance in instances:
        if not instance.enabled:
            continue
        poll["instances_enabled"] += 1
        if instance.state == INSTANCE_OK:
            poll["instances_ok"] += 1
        if instance.last_ok_at == 0:
            poll["stalest_success_age_seconds"] = -1
            continue
        age = now - instance.last_ok_at
        if poll["stalest_success_age_seconds"] >= 0 and age > poll["stalest_success_age_seconds"]:
            poll["stalest_success_age_seconds"] = age

    prowlarr: dict[str, Any] = {
        "configured": False,
        "enabled": False,
        "indexers": sum(1 for k in trackers if k.prowlarr_synced),
        "last_sync_at": 0,
    }
    try:
        cfg = await deps.store.get_prowlarr()
    except NotFoundError:
        pass  # optional throughout
    else:
        prowlarr.update(
            configured=True,
            enabled=cfg.enabled,
            last_sync_at=cfg.last_sync_at,
        )
        if cfg.last_error:
            prowlarr["last_error"] = cfg.last_error

    return {
        "app": {
            "version": deps.version,
            "commit": deps.commit,
            # One field, named for what it is. The Go build called this
            # `go_version` and the dashboard labelled the row "Go"; keeping
            # that key would have printed "Go: Python 3.13.5".
            "runtime": f"Python {platform.python_version()}",
            "started_at": int(deps.started.timestamp()),
            "uptime_seconds": max(0, now - int(deps.started.timestamp())),
            "schema_version": schema.applied,
            "schema_available": schema.available,
            "db_size_bytes": await deps.store.database_size(),
            "revision": deps.store.revision,
            "sessions": await deps.store.count_sessions(),
            "sse_clients": deps.hub.client_count,
        },
        "totals": totals.as_json(),
        "poll": poll,
        "prowlarr": prowlarr,
        "retention": {
            "samples_hours": int(deps.config.database.retain_samples.total_seconds() // 3600),
            "rollups_hours": int(deps.config.database.retain_rollups.total_seconds() // 3600),
            "audit_hours": int(deps.config.database.retain_audit.total_seconds() // 3600),
            "maintenance_hour": deps.config.database.maintenance_hour,
        },
        "activity": activity.as_json(),
        # Cumulative per hour, instance-wide. The client differences
        # consecutive points to get per-hour throughput.
        "series": [p.as_json() for p in series],
        # Cumulative upload per hour, per tracker, for the stacked chart.
        "tracker_series": tracker_upload_series(trackers, tracker_points),
        "range": range_key,
    }


@read.get("/audit")
async def audit(request: Request, deps: DepsDep) -> dict[str, Any]:
    limit = int(request.query_params.get("limit") or 0)
    before = int(request.query_params.get("before") or 0)
    entries = await deps.store.audit(limit=limit, before_id=before)
    # Always present, unlike the torrent listing's — the Go envelopes
    # differ here and both are reproduced as they were.
    return {
        "items": [e.model_dump() for e in entries],
        "next_cursor": str(entries[-1].id) if entries else "",
    }


# ── Prowlarr ─────────────────────────────────────────────────────────────


@read.get("/prowlarr")
async def get_prowlarr(deps: DepsDep) -> dict[str, Any]:
    try:
        return (await deps.store.get_prowlarr()).as_json()
    except NotFoundError:
        # Prowlarr is optional: "not set up" is a state the settings page
        # renders, not an error it reports.
        return {"configured": False}


class ProwlarrBody(Body):
    base_url: str
    api_key: str = ""
    enabled: bool = True


@write.put("/prowlarr")
async def set_prowlarr(body: ProwlarrBody, deps: DepsDep) -> dict[str, Any]:
    service: tm_indexer.Service = _need(deps.indexer, "the Prowlarr client")
    if body.api_key:
        # Verify before saving, so a wrong key is reported in the form
        # rather than in a log line nobody reads.
        await service.test(body.base_url, body.api_key)
    await deps.store.set_prowlarr(
        ProwlarrConfig(base_url=body.base_url, api_key=body.api_key, enabled=body.enabled)
    )
    return (await deps.store.get_prowlarr()).as_json()


@write.delete("/prowlarr")
async def delete_prowlarr(deps: DepsDep) -> dict[str, bool]:
    await deps.store.delete_prowlarr()
    return {"ok": True}


@write.post("/prowlarr/sync")
async def sync_prowlarr(deps: DepsDep) -> dict[str, Any]:
    service: tm_indexer.Service = _need(deps.indexer, "the Prowlarr client")
    return (await service.sync()).as_json()


@read.get("/search")
async def search(request: Request, deps: DepsDep) -> dict[str, Any]:
    service: tm_indexer.Service = _need(deps.indexer, "the Prowlarr client")
    query = request.query_params

    categories: list[int] = []
    for raw in query.getlist("cat"):
        for part in raw.split(","):
            if part.strip():
                try:
                    categories.append(int(part))
                except ValueError as err:
                    raise ValidationError(f"category {part!r} is not a number") from err

    trackers: list[str] = []
    for raw in query.getlist("tracker"):
        trackers += [p.strip() for p in raw.split(",") if p.strip()]

    try:
        result = await service.search(
            tm_indexer.SearchRequest(
                query=(query.get("q") or "").strip(),
                trackers=trackers,
                categories=categories,
                type=query.get("type") or "search",
                limit=int(query.get("limit") or 0),
            )
        )
    except ValueError as err:
        raise ValidationError(str(err)) from err
    return result.as_json()


# ── Content groups ───────────────────────────────────────────────────────


@read.get("/content/groups")
async def content_groups(request: Request, deps: DepsDep) -> dict[str, Any]:
    query = request.query_params
    page = await deps.store.content_groups(
        GroupFilter(
            min_hashes=int(query.get("min_hashes") or 0),
            missing_only=(query.get("missing") or "").lower() in ("1", "true", "yes"),
            query=(query.get("q") or "").strip(),
            tracker=(query.get("tracker") or "").strip(),
            limit=int(query.get("limit") or 0),
            cursor=query.get("cursor") or "",
        )
    )
    return page.as_json()


@read.get("/content/groups/{key}")
async def content_group(key: str, deps: DepsDep) -> dict[str, Any]:
    return (await deps.store.content_group(key)).as_json()


def _scan_status(progress: Any, deps: Any) -> dict[str, Any]:
    """The scan progress the banner reads, plus the two fields only the API
    can supply.

    `enabled` is configuration, not stored state, and `eta_seconds` is what
    an operator actually wants to know: how long the remaining work takes
    at the configured cadence. content.js reads both.
    """
    out = progress.as_json()
    out["enabled"] = deps.config.content.enabled
    interval = deps.config.content.interval.total_seconds()
    batch = deps.config.content.batch
    rate = batch / interval if interval > 0 and batch > 0 else 0.0
    out["eta_seconds"] = int(progress.pending / rate) if rate > 0 and progress.pending > 0 else 0
    # The prefix rather than the cursor: the full value is an infohash, and
    # there is no reason to hand one out.
    if len(progress.state.cursor) >= 2:
        out["cursor_prefix"] = progress.state.cursor[:2]
    return out


@read.get("/content/scan")
async def content_scan(deps: DepsDep) -> dict[str, Any]:
    return _scan_status(await deps.store.scan_progress(), deps)


@write.post("/content/scan/{command}")
async def content_scan_control(command: str, deps: DepsDep) -> dict[str, Any]:
    if command not in ("pause", "resume"):
        raise ValidationError(f"unknown scan command {command!r}")
    await deps.store.set_scan_paused(command == "pause")
    if command == "resume" and deps.content is not None:
        deps.content.trigger()
    return _scan_status(await deps.store.scan_progress(), deps)


@write.post("/content/rescan")
async def content_rescan(deps: DepsDep) -> dict[str, Any]:
    """Put every identity back in the queue.

    What a key-algorithm change needs, and the escape hatch when a scan
    went wrong.
    """
    count = await deps.store.rearm_content()
    if deps.content is not None:
        deps.content.trigger()
    return {"rearmed": count}


# ── Prepared uploads ─────────────────────────────────────────────────────


@read.get("/content/groups/{key}/draft")
async def get_draft(key: str, deps: DepsDep) -> dict[str, Any]:
    return (await deps.store.content_draft(key)).model_dump()


class DraftBody(Body):
    title: str = ""
    mediainfo: str = ""
    nfo: str = ""
    screenshots: str = ""
    notes: str = ""


@write.put("/content/groups/{key}/draft")
async def save_draft(key: str, body: DraftBody, deps: DepsDep) -> dict[str, Any]:
    await deps.store.save_content_draft(ContentDraft(layout_key=key, **body.model_dump()))
    return (await deps.store.content_draft(key)).model_dump()


class PrepareBody(Body):
    tracker: str
    category: str = ""
    source: RefBody | None = None
    draft: DraftBody = Field(default_factory=DraftBody)
    save_draft: bool = True


def _prepare_request(key: str, body: PrepareBody) -> tm_upload.PrepareRequest:
    return tm_upload.PrepareRequest(
        layout_key=key,
        tracker=body.tracker,
        source=(
            TorrentRef(instance=body.source.instance, hash=body.source.hash)
            if body.source
            else None
        ),
        draft=ContentDraft(layout_key=key, **body.draft.model_dump()),
        category=body.category,
        save_draft=body.save_draft,
    )


@write.post("/content/groups/{key}/prepare")
async def prepare_upload(key: str, body: PrepareBody, deps: DepsDep) -> dict[str, Any]:
    service: tm_upload.Service = _need(deps.upload, "upload preparation")
    return (await service.prepare(_prepare_request(key, body))).as_json()


@read.get("/content/groups/{key}/torrent")
async def prepared_torrent(key: str, request: Request, deps: DepsDep) -> Response:
    """The rewritten .torrent itself.

    A GET so the browser can download it directly; it carries no secret the
    session does not already imply, and the announce URL inside is the
    operator's own.
    """
    service: tm_upload.Service = _need(deps.upload, "upload preparation")
    tracker = (request.query_params.get("tracker") or "").strip()
    if not tracker:
        raise ValidationError("a tracker is required")
    data, filename = await service.torrent(
        tm_upload.PrepareRequest(layout_key=key, tracker=tracker)
    )
    return Response(
        content=data,
        media_type="application/x-bittorrent",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ── Per-tracker upload rules ─────────────────────────────────────────────


@read.get("/trackers/{slug}/upload")
async def get_upload_template(slug: str, deps: DepsDep) -> dict[str, Any]:
    """The tracker's rules, and the built-in defaults alongside them.

    The editor shows what a blank field will actually produce, so it needs
    both.
    """
    await deps.store.get_tracker(slug)
    return {
        "template": (await deps.store.upload_template(slug)).model_dump(),
        "defaults": {
            "title_format": tm_upload.DEFAULT_TITLE,
            "description": tm_upload.DEFAULT_DESCRIPTION,
        },
    }


class UploadTemplateBody(Body):
    enabled: bool = True
    title_format: str = ""
    description: str = ""
    source_flag: str = ""
    set_private: bool = True
    announce_url: str = ""
    min_description: int = 0
    default_category: int = 0
    upload_url: str = ""
    rules: str = ""


@write.put("/trackers/{slug}/upload")
async def set_upload_template(slug: str, body: UploadTemplateBody, deps: DepsDep) -> dict[str, Any]:
    await deps.store.get_tracker(slug)
    template = UploadTemplate(tracker=slug, **body.model_dump())
    try:
        tm_upload.validate(template)
    except tm_upload.TemplateInvalid as err:
        # Reported here so it shows up in the editor rather than at upload
        # time, when the operator is mid-submission.
        raise ValidationError(str(err)) from err
    await deps.store.set_upload_template(template)
    return {
        "template": (await deps.store.upload_template(slug)).model_dump(),
        "defaults": {
            "title_format": tm_upload.DEFAULT_TITLE,
            "description": tm_upload.DEFAULT_DESCRIPTION,
        },
    }


@write.delete("/trackers/{slug}/upload/announce")
async def clear_upload_announce(slug: str, deps: DepsDep) -> dict[str, bool]:
    await deps.store.clear_upload_announce(slug)
    return {"ok": True}
