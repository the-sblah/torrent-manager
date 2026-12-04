"""The library: categories and subcategories, the qBittorrent mapping, and
the works and releases filed under them. See docs/library.md."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import FileResponse
from pydantic import Field

from tm import action as tm_action
from tm.api.deps import Deps, deps_of, require_csrf, require_session
from tm.api.errors import NotImplementedYetError, ValidationError
from tm.api.routes import Body, items
from tm.models import TorrentRef
from tm.store import NotFoundError, UnsortedFilter, WorkFilter, WriteBack

__all__ = ["read", "write"]

DepsDep = Annotated[Deps, Depends(deps_of)]

read = APIRouter(prefix="/api/v1", dependencies=[Depends(require_session)])
write = APIRouter(prefix="/api/v1", dependencies=[Depends(require_session), Depends(require_csrf)])


# ── Categories ───────────────────────────────────────────────────────────


@read.get("/library/categories")
async def list_categories(deps: DepsDep) -> dict[str, Any]:
    """The whole tree, with work and release counts. Small enough — tens of
    rows — that the home page and the admin both take all of it."""
    return items([c.model_dump() for c in await deps.store.category_tree()])


class CategoryBody(Body):
    name: str
    # 0 for a top-level category.
    parent: int = 0
    kind: str = ""
    slug: str = ""
    position: int = -1


@write.post("/library/categories", status_code=201)
async def create_category(body: CategoryBody, deps: DepsDep) -> dict[str, Any]:
    created = await deps.store.create_category(
        body.name, parent=body.parent, kind=body.kind, slug=body.slug, position=body.position
    )
    return created.model_dump()


class CategoryPatch(Body):
    # Every field optional: an omitted one is left alone.
    name: str | None = None
    slug: str | None = None
    position: int | None = None
    kind: str | None = None
    parent: int | None = None


@write.put("/library/categories/{category_id}")
async def update_category(category_id: int, body: CategoryPatch, deps: DepsDep) -> dict[str, Any]:
    updated = await deps.store.update_category(
        category_id,
        name=body.name,
        slug=body.slug,
        position=body.position,
        kind=body.kind,
        parent=body.parent,
    )
    return updated.model_dump()


@write.delete("/library/categories/{category_id}")
async def delete_category(category_id: int, deps: DepsDep, move_to: str = "") -> dict[str, bool]:
    """``?move_to=`` is another subcategory's id, or ``unsorted``. Required
    when the subcategory holds works: nothing is dropped silently."""
    await deps.store.delete_category(category_id, move_to=move_to)
    return {"ok": True}


# ── qBittorrent mapping ──────────────────────────────────────────────────


class QbitBody(Body):
    primary: str = ""
    aliases: list[str] = Field(default_factory=list)


@write.put("/library/categories/{category_id}/qbit")
async def set_qbit(category_id: int, body: QbitBody, deps: DepsDep) -> dict[str, Any]:
    """Replace a subcategory's qBittorrent names in one call, so the admin
    form's save is atomic: a name taken elsewhere leaves nothing changed."""
    updated = await deps.store.set_category_qbit(category_id, body.primary, body.aliases)
    # A newly mapped name files its Unsorted releases now, not at the next tick.
    if deps.library is not None:
        deps.library.trigger()
    return updated.model_dump()


@read.get("/library/qbit-categories")
async def qbit_categories(deps: DepsDep) -> dict[str, Any]:
    """qBittorrent category names in use on the instances, and what each
    maps to — the admin's list of names still to map."""
    return items([q.model_dump() for q in await deps.store.qbit_categories_in_use()])


# ── Unsorted, and filing ─────────────────────────────────────────────────


def _unsorted_filter(params: Any) -> UnsortedFilter:
    def number(name: str) -> int:
        raw = params.get(name) or "0"
        return int(raw) if str(raw).isdigit() else 0

    return UnsortedFilter(
        query=params.get("q") or "",
        tracker=params.get("tracker") or "",
        qbit=params.get("qbit") or "",
        instance=number("instance"),
        limit=number("limit") or 100,
        cursor=params.get("cursor") or "",
    )


@read.get("/library/unsorted")
async def unsorted(request: Request, deps: DepsDep) -> dict[str, Any]:
    """Held releases not filed yet. Filters: ``q`` (name), ``tracker``
    (slug, or ``-`` for unattributed), ``qbit`` (category, or ``-`` for
    none), ``instance``."""
    page = await deps.store.unsorted_releases(_unsorted_filter(request.query_params))
    out: dict[str, Any] = {"items": [r.model_dump() for r in page.items], "total": page.total}
    if page.next_cursor:
        out["next_cursor"] = page.next_cursor
    return out


class UnsortedQuery(Body):
    q: str = ""
    tracker: str = ""
    qbit: str = ""
    instance: int = 0


class AssignBody(Body):
    # Either ids, or a filter over the Unsorted list selecting every match.
    releases: list[int] = Field(default_factory=list)
    filter: UnsortedQuery | None = None
    # 0 sends the releases back to Unsorted.
    subcategory: int = 0
    # Also set the qBittorrent category of the held torrents to the
    # subcategory's primary name, where it differs.
    write_back: bool = True


async def _write_back(deps: Deps, plan: list[WriteBack]) -> dict[str, Any] | None:
    """Set qBittorrent categories through the action dispatcher, so the
    change is audited, fans out across instances, and a failure on one
    instance is reported beside the success on another."""
    if not plan:
        return None
    if deps.actions is None:
        raise NotImplementedYetError("actions are not available in this build")
    by_target: dict[str, list[TorrentRef]] = {}
    for item in plan:
        by_target.setdefault(item.target, []).append(item.ref)
    limit = deps.config.actions.max_batch
    merged = tm_action.Result()
    for target, refs in sorted(by_target.items()):
        for start in range(0, len(refs), limit):
            result = await deps.actions.do(
                tm_action.Request(
                    action=tm_action.SET_CATEGORY,
                    targets=refs[start : start + limit],
                    params=tm_action.Params(category=target, create_missing=True, keep_files=True),
                    actor="ui",
                )
            )
            merged.ok += result.ok
            merged.failed += result.failed
    return {"torrents": len(plan), **merged.as_json()}


@write.post("/library/releases/assign")
async def assign(body: AssignBody, deps: DepsDep) -> dict[str, Any]:
    """File releases into a subcategory, or back to Unsorted with
    ``subcategory`` 0."""
    ids = list(body.releases)
    if body.filter is not None:
        ids += await deps.store.unsorted_ids(
            UnsortedFilter(
                query=body.filter.q,
                tracker=body.filter.tracker,
                qbit=body.filter.qbit,
                instance=body.filter.instance,
            )
        )
    if not body.subcategory:
        return {"unsorted": await deps.store.unsort_releases(ids)}
    report = await deps.store.assign_releases(ids, body.subcategory)
    return {
        "assigned": report.assigned,
        "skipped": report.skipped,
        "works_created": report.works_created,
        "write_back": await _write_back(deps, report.write_back) if body.write_back else None,
        # What write_back would change, reported even when it was not asked
        # for, so the UI can offer it afterwards.
        "mismatched": len(report.write_back),
    }


class MoveReleaseBody(Body):
    work: int


@write.put("/library/releases/{release_id}")
async def move_release(release_id: int, body: MoveReleaseBody, deps: DepsDep) -> dict[str, bool]:
    await deps.store.move_release(release_id, body.work)
    return {"ok": True}


# ── Works ────────────────────────────────────────────────────────────────


class WorkPatch(Body):
    title: str | None = None
    year: int | None = None
    subcategory: int | None = None


@write.put("/library/works/{work_id}")
async def update_work(work_id: int, body: WorkPatch, deps: DepsDep) -> dict[str, int]:
    """Rename, correct the year, or move to another subcategory of the same
    kind. ``id`` in the answer differs from the path's when the move merged
    the work into one already there."""
    landed = await deps.store.update_work(
        work_id, title=body.title, year=body.year, subcategory=body.subcategory
    )
    return {"id": landed}


class MergeBody(Body):
    into: int
    works: list[int]


@write.post("/library/works/merge")
async def merge_works(body: MergeBody, deps: DepsDep) -> dict[str, int]:
    await deps.store.merge_works(body.into, body.works)
    return {"id": body.into}


class WorkIgnoresBody(Body):
    # slug → true (ignore here), false (count here though the category
    # ignores it), null (no override).
    trackers: dict[str, bool | None]


@write.put("/library/works/{work_id}/ignores")
async def set_work_ignores(work_id: int, body: WorkIgnoresBody, deps: DepsDep) -> dict[str, bool]:
    await deps.store.set_work_ignores(work_id, body.trackers)
    return {"ok": True}


# ── qBittorrent categories ───────────────────────────────────────────────


@read.get("/library/qbit/mismatches")
async def mismatches(deps: DepsDep, subcategory: int = 0) -> dict[str, Any]:
    """Held torrents whose qBittorrent category disagrees with where they
    are filed."""
    plan = await deps.store.qbit_mismatches(subcategory=subcategory)
    return items(
        [
            {
                "instance": w.ref.instance,
                "hash": w.ref.hash,
                "current": w.current,
                "target": w.target,
            }
            for w in plan
        ]
    )


class ApplyBody(Body):
    # 0 applies every subcategory's mapping.
    subcategory: int = 0


@write.post("/library/qbit/apply")
async def apply_mapping(body: ApplyBody, deps: DepsDep) -> dict[str, Any]:
    plan = await deps.store.qbit_mismatches(subcategory=body.subcategory)
    return {"write_back": await _write_back(deps, plan)}


@write.post("/library/sync")
async def sync(deps: DepsDep) -> dict[str, int]:
    """Run the held-torrent sync now rather than at the next tick."""
    report = await deps.store.sync_held_releases()
    return {
        "created": report.created,
        "attached": report.attached,
        "backfilled": report.backfilled,
        "merged": report.merged,
        "placed": report.placed,
    }


# ── Browsing ─────────────────────────────────────────────────────────────


@read.get("/library/works")
async def list_works(request: Request, deps: DepsDep) -> dict[str, Any]:
    """Works, filtered by ``category`` — a subcategory's path, or a
    top-level category's for all of its subcategories at once — and ``q``;
    ordered by ``sort``."""
    params = request.query_params
    subcategories: list[int] = []
    if params.get("category"):
        target = await deps.store.resolve_category(params["category"])
        subcategories = [c.id for c in target.children] if not target.parent else [target.id]
        if not subcategories:
            # A top-level category with no subcategories holds nothing; an
            # empty filter would mean "everything" instead.
            return {"items": [], "total": 0}
    limit = params.get("limit") or ""
    page = await deps.store.works_page(
        WorkFilter(
            subcategories=subcategories,
            query=params.get("q") or "",
            sort=params.get("sort") or "title",
            unseeded=params.get("unseeded") in ("1", "true"),
            limit=int(limit) if limit.isdigit() else 0,
            cursor=params.get("cursor") or "",
        )
    )
    out: dict[str, Any] = {"items": [w.model_dump() for w in page.items], "total": page.total}
    if page.next_cursor:
        out["next_cursor"] = page.next_cursor
    return out


@read.get("/library/works/{work_id}")
async def get_work(work_id: int, deps: DepsDep) -> dict[str, Any]:
    return (await deps.store.work_detail(work_id)).model_dump()


@read.get("/library/works/{work_id}/texts")
async def work_texts(work_id: int, deps: DepsDep) -> dict[str, Any]:
    """Every description, NFO and pasted screenshot list of a work's
    releases, for its Description and Screenshots tabs."""
    return items([t.model_dump() for t in await deps.store.work_texts(work_id)])


@read.get("/library/releases/{release_id}/texts/{kind}")
async def release_text(release_id: int, kind: str, deps: DepsDep) -> dict[str, str]:
    """A description or NFO carried over from an import."""
    return {"kind": kind, "body": await deps.store.release_text(release_id, kind)}


# ── Image sites ──────────────────────────────────────────────────────────


@read.get("/image-domains")
async def image_domains(deps: DepsDep) -> dict[str, Any]:
    """The sites a presentation may load images from, and those blocked."""
    return items([d.model_dump() for d in await deps.store.image_domains()])


class ImageDomainBody(Body):
    # A host or a URL; the site it belongs to is recorded unless exact.
    host: str
    state: str
    exact: bool = False


@write.put("/image-domains")
async def set_image_domain(body: ImageDomainBody, deps: DepsDep) -> dict[str, Any]:
    return (await deps.store.set_image_domain(body.host, body.state, exact=body.exact)).model_dump()


@write.delete("/image-domains/{domain}")
async def forget_image_domain(domain: str, deps: DepsDep) -> dict[str, bool]:
    await deps.store.forget_image_domain(domain)
    return {"ok": True}


# ── The disk ─────────────────────────────────────────────────────────────


@read.get("/library/disk")
async def disk_status(deps: DepsDep) -> dict[str, Any]:
    """The last disk scan, and what it found unseeded."""
    status = await deps.store.disk_status()
    status.enabled = deps.disk is not None and deps.disk.enabled
    return status.model_dump()


@write.post("/library/disk/run")
async def run_disk(deps: DepsDep) -> dict[str, bool]:
    """Scan the disk now rather than at the next tick."""
    if deps.disk is None or not deps.disk.enabled:
        raise ValidationError("no library root is configured; see disk.roots")
    deps.disk.trigger()
    return {"ok": True}


# ── TMDB ─────────────────────────────────────────────────────────────────


def _lookup(deps: Deps) -> Any:
    if deps.tmdb is None:
        raise NotImplementedYetError("TMDB lookups are not available in this process")
    return deps.tmdb


@read.get("/library/tmdb")
async def get_tmdb(deps: DepsDep) -> dict[str, Any]:
    """Whether TMDB is set up — never the key — and how far the lookups are."""
    try:
        out = (await deps.store.get_tmdb()).as_json()
    except NotFoundError:
        out = {"configured": False}
    out["backlog"] = await deps.store.tmdb_backlog()
    return out


class TmdbBody(Body):
    # Empty keeps the stored key, so the settings form never holds it.
    api_key: str = ""
    language: str | None = None
    enabled: bool | None = None


@write.put("/library/tmdb")
async def set_tmdb(body: TmdbBody, deps: DepsDep) -> dict[str, Any]:
    cfg = await deps.store.set_tmdb(
        api_key=body.api_key.strip(), language=body.language, enabled=body.enabled
    )
    if deps.tmdb is not None:
        deps.tmdb.trigger()
    return cfg.as_json()


@write.delete("/library/tmdb")
async def clear_tmdb(deps: DepsDep) -> dict[str, bool]:
    await deps.store.clear_tmdb()
    return {"ok": True}


@write.post("/library/tmdb/run")
async def run_tmdb(deps: DepsDep) -> dict[str, bool]:
    """Start a lookup pass now rather than at the next tick."""
    _lookup(deps).trigger()
    return {"ok": True}


@read.get("/library/works/{work_id}/tmdb")
async def tmdb_candidates(work_id: int, deps: DepsDep) -> dict[str, Any]:
    """Search results that were not a confident match, best first."""
    return items([c.as_json() for c in await deps.store.tmdb_candidates(work_id)])


class TmdbSearchBody(Body):
    query: str
    year: int = 0


@write.post("/library/works/{work_id}/tmdb/search")
async def tmdb_search(work_id: int, body: TmdbSearchBody, deps: DepsDep) -> dict[str, Any]:
    """A search a person runs from the work view, for when the automatic
    one found nothing or the wrong thing."""
    detail = await deps.store.work_detail(work_id)
    results = await _lookup(deps).search(detail.work.kind, body.query, body.year)
    return items([c.as_json() for c in results])


class TmdbPickBody(Body):
    tmdb_id: int
    tmdb_type: str


@write.post("/library/works/{work_id}/tmdb")
async def tmdb_pick(work_id: int, body: TmdbPickBody, deps: DepsDep) -> dict[str, bool]:
    await _lookup(deps).pick(work_id, body.tmdb_type, body.tmdb_id)
    return {"ok": True}


@write.delete("/library/works/{work_id}/tmdb")
async def tmdb_reset(work_id: int, deps: DepsDep) -> dict[str, bool]:
    """Forget the match and look the work up again."""
    await deps.store.reset_tmdb(work_id)
    if deps.tmdb is not None:
        deps.tmdb.trigger()
    return {"ok": True}


@read.get("/library/works/{work_id}/poster", response_model=None)
async def poster(work_id: int, deps: DepsDep) -> FileResponse | Response:
    """The poster, cached on disk the first time it is asked for. The
    browser never talks to TMDB."""
    path = await _lookup(deps).poster(work_id) if deps.tmdb is not None else None
    if path is None:
        return Response(status_code=404)
    return FileResponse(path, headers={"Cache-Control": "max-age=604800"})
