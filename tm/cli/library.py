"""``tm library``: categories, the qBittorrent mapping, and the catalogue.

A category is named by its path — ``video`` or ``video/movies`` — or by id.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from tm.action import SET_CATEGORY, Dispatcher, Params, Request
from tm.cli import EXIT_CONFIG, EXIT_WARNINGS, app
from tm.cli.common import confirm, open_store, run, state_of
from tm.cli.output import format_bytes, render, truncate
from tm.config import Config
from tm.library import sharewood
from tm.models import KINDS, TorrentRef
from tm.qbit import Pool
from tm.sse import Hub
from tm.store import UNSORTED, Store, UnsortedFilter, WriteBack

library_app = typer.Typer(
    help="The library: categories and the content filed in them.", no_args_is_help=True
)
category_app = typer.Typer(help="Categories and subcategories.", no_args_is_help=True)
library_app.add_typer(category_app, name="category")
app.add_typer(library_app, name="library")

KIND_HELP = f"how titles are recognised: {', '.join(KINDS)}"


# ── Categories ───────────────────────────────────────────────────────────


@category_app.command("list")
def list_categories(ctx: typer.Context) -> None:
    """The category tree, with what each holds and how it maps to qBittorrent."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            tree = await store.category_tree()
        rows: list[list[str]] = []
        for top in tree:
            rows.append(
                [
                    top.path,
                    top.name,
                    "",
                    str(top.works),
                    str(top.releases),
                    "",
                ]
            )
            for child in top.children:
                qbit = ", ".join(f"{q.name}{'*' if q.primary else ''}" for q in child.qbit)
                rows.append(
                    [
                        child.path,
                        f"  {child.name}",
                        child.kind,
                        str(child.works),
                        str(child.releases),
                        qbit,
                    ]
                )
        render(
            state.output,
            ["PATH", "NAME", "KIND", "WORKS", "RELEASES", "QBITTORRENT (*=primary)"],
            rows,
            [c.model_dump() for c in tree],
        )

    run(body)


@category_app.command("add")
def add_category(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="display name")],
    parent: Annotated[
        str, typer.Option("--parent", help="the top-level category, for a subcategory")
    ] = "",
    kind: Annotated[str, typer.Option("--kind", help=KIND_HELP)] = "",
    slug: Annotated[
        str, typer.Option("--slug", help="URL segment; derived from the name if omitted")
    ] = "",
) -> None:
    """Add a top-level category, or a subcategory with --parent."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            parent_id = (await store.resolve_category(parent)).id if parent else 0
            created = await store.create_category(name, parent=parent_id, kind=kind, slug=slug)
        typer.echo(f"added {created.path} ({created.id})")

    run(body)


@category_app.command("edit")
def edit_category(
    ctx: typer.Context,
    ref: Annotated[str, typer.Argument(help="path or id")],
    name: Annotated[str | None, typer.Option("--name")] = None,
    slug: Annotated[str | None, typer.Option("--slug")] = None,
    position: Annotated[int | None, typer.Option("--position")] = None,
    kind: Annotated[str | None, typer.Option("--kind", help=KIND_HELP)] = None,
    parent: Annotated[
        str | None, typer.Option("--parent", help="move under this category; '' for top level")
    ] = None,
) -> None:
    """Change a category. Omitted options are left alone."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            target = await store.resolve_category(ref)
            parent_id: int | None = None
            if parent is not None:
                parent_id = (await store.resolve_category(parent)).id if parent else 0
            updated = await store.update_category(
                target.id, name=name, slug=slug, position=position, kind=kind, parent=parent_id
            )
        typer.echo(f"updated {updated.path}")

    run(body)


@category_app.command("remove")
def remove_category(
    ctx: typer.Context,
    ref: Annotated[str, typer.Argument(help="path or id")],
    move_to: Annotated[
        str,
        typer.Option("--move-to", help=f"where its works go: a subcategory, or {UNSORTED!r}"),
    ] = "",
) -> None:
    """Remove a category. A subcategory holding works needs --move-to."""
    state = state_of(ctx)
    confirm(state, f"Remove category {ref}?")

    async def body() -> None:
        async with open_store(state.cfg) as store:
            target = await store.resolve_category(ref)
            destination = move_to
            if move_to and move_to != UNSORTED:
                destination = str((await store.resolve_category(move_to)).id)
            await store.delete_category(target.id, move_to=destination)
        typer.echo(f"removed {target.path}")

    run(body)


# ── qBittorrent mapping ──────────────────────────────────────────────────


@category_app.command("map")
def map_qbit(
    ctx: typer.Context,
    ref: Annotated[str, typer.Argument(help="subcategory path or id")],
    qbit_category: Annotated[str, typer.Argument(help="the qBittorrent category name")],
    alias: Annotated[
        bool, typer.Option("--alias", help="recognise it when reading, but write the primary")
    ] = False,
) -> None:
    """Map a qBittorrent category onto a subcategory. Without --alias it
    becomes the primary name, which tm writes when it sets a category."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            target = await store.resolve_category(ref)
            await store.map_qbit(target.id, qbit_category, primary=not alias)
        role = "alias" if alias else "primary"
        typer.echo(f"{qbit_category} → {target.path} ({role})")

    run(body)


@category_app.command("unmap")
def unmap_qbit(
    ctx: typer.Context,
    qbit_category: Annotated[str, typer.Argument(help="the qBittorrent category name")],
) -> None:
    """Remove a qBittorrent category from whichever subcategory has it."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            await store.unmap_qbit(qbit_category)
        typer.echo(f"unmapped {qbit_category}")

    run(body)


@library_app.command("qbit")
def qbit_in_use(ctx: typer.Context) -> None:
    """qBittorrent categories in use on the instances, and what each maps to."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            in_use = await store.qbit_categories_in_use()
        render(
            state.output,
            ["QBITTORRENT", "TORRENTS", "MAPS TO"],
            [[q.name, str(q.torrents), q.path or "-"] for q in in_use],
            [q.model_dump() for q in in_use],
        )

    run(body)


# ── Releases ─────────────────────────────────────────────────────────────


@library_app.command("sync")
def sync(ctx: typer.Context) -> None:
    """File every held torrent into a release now, and place what the
    qBittorrent mapping can. `tm serve` does this every minute."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            report = await store.sync_held_releases()
        typer.echo(
            f"created {report.created}, attached {report.attached}, merged {report.merged}, "
            f"learned files for {report.backfilled}, filed by mapping {report.placed}"
        )

    run(body)


disk_app = typer.Typer(help="The media library on disk.", no_args_is_help=True)
library_app.add_typer(disk_app, name="disk")


@disk_app.command("scan")
def disk_scan(ctx: typer.Context) -> None:
    """Walk the library roots now and match their files to the live
    torrents by inode. `tm serve` does this on `disk.interval`."""
    state = state_of(ctx)

    async def body() -> None:
        from tm.library.disk import DiskScan

        async with open_store(state.cfg) as store:
            scanner = DiskScan(store, state.cfg.disk)
            if not scanner.enabled:
                typer.echo("no library root configured: set disk.roots", err=True)
                raise typer.Exit(EXIT_CONFIG)
            report = await scanner.once()
        unseeded = [i for i in report.items if i.unseeded_files]
        typer.echo(
            f"{len(report.items)} items, {len(unseeded)} unseeded "
            f"({format_bytes(sum(i.unseeded_size for i in unseeded))}); "
            f"{report.torrents} live torrents, {report.missing} not found on disk"
        )

    run(body)


@disk_app.command("status")
def disk_status(ctx: typer.Context) -> None:
    """The last disk scan, and what it found unseeded."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            status = await store.disk_status()
        status.enabled = bool(state.cfg.disk.roots)
        data = status.model_dump()
        render(state.output, ["FIELD", "VALUE"], [[k, str(v)] for k, v in data.items()], data)

    run(body)


@disk_app.command("unseeded")
def disk_unseeded(ctx: typer.Context) -> None:
    """Folders of the library with files no live torrent holds."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            items = await store.unseeded_disk_items()
        render(
            state.output,
            ["PATH", "UNSEEDED", "FILES", "SIZE"],
            [
                [
                    truncate(i.path, 70),
                    str(i.unseeded_files),
                    str(i.file_count),
                    format_bytes(i.unseeded_size),
                ]
                for i in items
            ],
            [
                {
                    "path": i.path,
                    "unseeded_files": i.unseeded_files,
                    "files": i.file_count,
                    "unseeded_size": i.unseeded_size,
                }
                for i in items
            ],
        )

    run(body)


def _filter(query: str, qbit: str, tracker: str, instance: int, limit: int = 100) -> UnsortedFilter:
    return UnsortedFilter(query=query, qbit=qbit, tracker=tracker, instance=instance, limit=limit)


QueryOpt = Annotated[str, typer.Option("--query", "-q", help="name contains")]
QbitOpt = Annotated[str, typer.Option("--qbit", help="qBittorrent category; '-' for none")]
TrackerOpt = Annotated[str, typer.Option("--tracker", help="tracker slug; '-' for unattributed")]
InstanceOpt = Annotated[int, typer.Option("--instance", help="instance id")]


@library_app.command("unsorted")
def unsorted(
    ctx: typer.Context,
    query: QueryOpt = "",
    qbit: QbitOpt = "",
    tracker: TrackerOpt = "",
    instance: InstanceOpt = 0,
    limit: Annotated[int, typer.Option("--limit")] = 50,
) -> None:
    """Held releases not filed yet."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            page = await store.unsorted_releases(_filter(query, qbit, tracker, instance, limit))
        rows = [
            [
                str(r.id),
                truncate(r.name, 60),
                format_bytes(r.size),
                ", ".join(sorted({c.category or "-" for c in r.held})),
                ", ".join(sorted({c.tracker or "-" for c in r.held})),
            ]
            for r in page.items
        ]
        render(
            state.output,
            ["ID", "NAME", "SIZE", "QBITTORRENT", "TRACKER"],
            rows,
            {"items": [r.model_dump() for r in page.items], "total": page.total},
        )
        if state.output == "table" and page.total > len(page.items):
            typer.echo(f"\n{len(page.items)} of {page.total}; raise --limit for more", err=True)

    run(body)


async def _write_back(store: Store, cfg: Config, plan: list[WriteBack]) -> tuple[int, int]:
    """Set qBittorrent categories through the dispatcher, as the UI does.
    Returns (torrents changed, instances that failed)."""
    if not plan:
        return 0, 0
    pool = Pool()
    failed = 0
    try:
        dispatcher = Dispatcher(store, pool, Hub(), cfg.actions, cfg.poll)
        by_target: dict[str, list[TorrentRef]] = {}
        for item in plan:
            by_target.setdefault(item.target, []).append(item.ref)
        for target, refs in sorted(by_target.items()):
            for start in range(0, len(refs), cfg.actions.max_batch):
                result = await dispatcher.do(
                    Request(
                        action=SET_CATEGORY,
                        targets=refs[start : start + cfg.actions.max_batch],
                        params=Params(category=target, create_missing=True, keep_files=True),
                        actor="cli",
                    )
                )
                for bad in result.failed:
                    typer.echo(f"failed  {bad.name or bad.instance}: {bad.error}", err=True)
                failed += len(result.failed)
    finally:
        await pool.aclose()
    return len(plan), failed


@library_app.command("assign")
def assign(
    ctx: typer.Context,
    subcategory: Annotated[str, typer.Argument(help="subcategory path, e.g. video/movies")],
    releases: Annotated[list[int] | None, typer.Argument(help="release ids")] = None,
    query: QueryOpt = "",
    qbit: QbitOpt = "",
    tracker: TrackerOpt = "",
    instance: InstanceOpt = 0,
    write_back: Annotated[
        bool,
        typer.Option(
            "--write-back/--no-write-back",
            help="also set each torrent's qBittorrent category to the subcategory's primary",
        ),
    ] = True,
) -> None:
    """File releases into a subcategory: by id, or every Unsorted release a
    filter selects."""
    state = state_of(ctx)
    by_filter = bool(query or qbit or tracker or instance)
    if not releases and not by_filter:
        typer.echo("tm: name release ids, or select them with a filter", err=True)
        raise typer.Exit(EXIT_CONFIG)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            target = await store.resolve_category(subcategory)
            ids = list(releases or [])
            if by_filter:
                ids += await store.unsorted_ids(_filter(query, qbit, tracker, instance))
            report = await store.assign_releases(ids, target.id)
            typer.echo(
                f"filed {report.assigned} into {target.path} "
                f"({report.works_created} new works, {report.skipped} left where they were)"
            )
            if report.write_back and not write_back:
                typer.echo(
                    f"{len(report.write_back)} torrents keep a different qBittorrent category; "
                    "`tm library apply-mapping` sets them",
                    err=True,
                )
            elif report.write_back:
                changed, failed = await _write_back(store, state.cfg, report.write_back)
                typer.echo(f"qBittorrent category set on {changed} torrents")
                if failed:
                    raise typer.Exit(EXIT_WARNINGS)

    run(body)


@library_app.command("unsort")
def unsort(
    ctx: typer.Context,
    releases: Annotated[list[int], typer.Argument(help="release ids")],
) -> None:
    """Send releases back to Unsorted."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            changed = await store.unsort_releases(releases)
        typer.echo(f"{changed} back to Unsorted")

    run(body)


@library_app.command("apply-mapping")
def apply_mapping(
    ctx: typer.Context,
    subcategory: Annotated[str, typer.Argument(help="subcategory path; all when omitted")] = "",
) -> None:
    """Set the qBittorrent category of filed torrents that disagree with
    their subcategory's primary name."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            sub_id = (await store.resolve_category(subcategory)).id if subcategory else 0
            plan = await store.qbit_mismatches(subcategory=sub_id)
            if not plan:
                typer.echo("every filed torrent already has its subcategory's category")
                return
            changed, failed = await _write_back(store, state.cfg, plan)
        typer.echo(f"qBittorrent category set on {changed} torrents")
        if failed:
            raise typer.Exit(EXIT_WARNINGS)

    run(body)


# ── Works ────────────────────────────────────────────────────────────────


work_app = typer.Typer(help="Works: the titles releases are filed under.", no_args_is_help=True)
library_app.add_typer(work_app, name="work")


@work_app.command("rename")
def rename_work(
    ctx: typer.Context,
    work: Annotated[int, typer.Argument(help="work id")],
    title: Annotated[str, typer.Argument()],
    year: Annotated[int | None, typer.Option("--year")] = None,
) -> None:
    """Rename a work. It keeps catching releases under its old title."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            await store.update_work(work, title=title, year=year)
        typer.echo(f"renamed work {work}")

    run(body)


@work_app.command("move")
def move_work(
    ctx: typer.Context,
    work: Annotated[int, typer.Argument(help="work id")],
    subcategory: Annotated[str, typer.Argument(help="subcategory path of the same kind")],
) -> None:
    """Move a work to another subcategory of the same kind."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            target = await store.resolve_category(subcategory)
            landed = await store.update_work(work, subcategory=target.id)
        merged = f", merged into work {landed}" if landed != work else ""
        typer.echo(f"moved work {work} to {target.path}{merged}")

    run(body)


@work_app.command("merge")
def merge_works(
    ctx: typer.Context,
    into: Annotated[int, typer.Argument(help="the work to keep")],
    others: Annotated[list[int], typer.Argument(help="works folded into it")],
) -> None:
    """Fold works into one — the same title parsed two ways."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            await store.merge_works(into, others)
        typer.echo(f"merged {len(others)} into work {into}")

    run(body)


# ── Importing ────────────────────────────────────────────────────────────


@library_app.command("import-sharewood")
def import_sharewood(
    ctx: typer.Context,
    path: Annotated[
        Path, typer.Argument(help="the sync-sharewood checkout (holding webserver.sqlite3)")
    ],
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="show where every category goes; write nothing")
    ] = False,
    workers: Annotated[
        int, typer.Option("--workers", help="processes for name parsing; 0 = one per core")
    ] = 0,
) -> None:
    """Import the sync-sharewood catalogue: every release it tracked, with its
    category, infohashes, tracker links, descriptions and NFOs.

    Its database is opened read-only. Safe to run again: it fills gaps and
    changes nothing it already knew.
    """
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            report = await sharewood.run(
                store,
                path,
                dry_run=dry_run,
                progress=lambda line: typer.echo(line, err=True),
                workers=workers or None,
            )
        if dry_run:
            render(
                state.output,
                ["LEGACY CATEGORY", "SUBCATEGORY", "GOES TO", "ROWS"],
                [[c, s, target, str(n)] for c, s, target, n in report.plan],
                {"plan": report.plan, "create": report.subcategories_created},
            )
            if report.subcategories_created:
                typer.echo("\nwould create: " + ", ".join(report.subcategories_created), err=True)
            return
        typer.echo(
            f"{report.rows} rows: {report.created} new releases, {report.joined} joined a "
            f"torrent you hold, {report.merged} merged, {report.skipped} skipped\n"
            f"filed {report.filed} ({report.works_created} new titles); "
            f"{report.texts} descriptions and NFOs, {report.torrents} .torrent files read; "
            f"{report.tmdb_seeded} titles given the TMDB id the catalogue knew"
        )
        if report.subcategories_created:
            typer.echo("created: " + ", ".join(report.subcategories_created))
        if report.orphans_attached:
            typer.echo(
                f"{report.orphans_attached} description folders with no catalogue row "
                "attached by their .torrent files"
            )
        if report.orphans_unmatched:
            typer.echo(
                "description folders matching no release: " + ", ".join(report.orphans_unmatched),
                err=True,
            )

    run(body)


# ── Image sites ──────────────────────────────────────────────────────────

images_app = typer.Typer(
    help="Sites a presentation may load images from; the rest are held back.",
    no_args_is_help=True,
)
library_app.add_typer(images_app, name="images")


@images_app.command("list")
def list_image_domains(ctx: typer.Context) -> None:
    """Every decided site: allowed, or blocked for good."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            domains = await store.image_domains()
        render(
            state.output,
            ["DOMAIN", "STATE"],
            [[d.domain, d.state] for d in domains],
            [d.model_dump() for d in domains],
        )

    run(body)


def _decide(ctx: typer.Context, host: str, decision: str, exact: bool) -> None:
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            saved = await store.set_image_domain(host, decision, exact=exact)
        typer.echo(f"{saved.domain}: {saved.state}")

    run(body)


ExactOption = Annotated[
    bool, typer.Option("--exact", help="this host only, not the whole site it belongs to")
]


@images_app.command("allow")
def allow_image_domain(
    ctx: typer.Context, host: Annotated[str, typer.Argument()], exact: ExactOption = False
) -> None:
    """Show images from a site (images2.imgbox.com means imgbox.com)."""
    _decide(ctx, host, "allowed", exact)


@images_app.command("block")
def block_image_domain(
    ctx: typer.Context, host: Annotated[str, typer.Argument()], exact: ExactOption = False
) -> None:
    """Never show images from a site, and stop asking about it."""
    _decide(ctx, host, "blocked", exact)


@images_app.command("forget")
def forget_image_domain(ctx: typer.Context, domain: Annotated[str, typer.Argument()]) -> None:
    """Undecide a site: its images are held back and asked about again."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            await store.forget_image_domain(domain)
        typer.echo(f"forgot {domain}")

    run(body)
