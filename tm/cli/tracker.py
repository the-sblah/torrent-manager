"""``tm tracker`` and ``tm prowlarr``."""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

import typer

from tm.action import AddRequest, AddSource, Dispatcher
from tm.cli import EXIT_FAILURE, app
from tm.cli.common import as_json, confirm, open_store, run, state_of
from tm.cli.output import format_ago, format_bytes, render, truncate
from tm.indexer import SearchRequest, Service
from tm.models import ENGINE_AUTHS, TRACKER_STATES, Policy, SiteIdentity, Tracker, TrackerStats
from tm.qbit import Pool
from tm.sites import PRESETS, USER_AGENT, Trace, headers_for
from tm.sites.flaresolverr import FlareSolverr
from tm.sites.worker import SiteStats
from tm.sse import Hub
from tm.store import ProwlarrConfig, normalise_site_url

tracker_app = typer.Typer(help="Trackers, their hosts and their policies.", no_args_is_help=True)
policy_app = typer.Typer(help="Per-tracker obligations.", no_args_is_help=True)
hosts_app = typer.Typer(help="Announce hosts.", no_args_is_help=True)
subcategories_app = typer.Typer(
    help="Which library subcategories a tracker takes: allowed, ignored or unset.",
    no_args_is_help=True,
)
tracker_app.add_typer(policy_app, name="policy")
tracker_app.add_typer(hosts_app, name="hosts")
tracker_app.add_typer(subcategories_app, name="subcategories")
account_app = typer.Typer(
    help="Your account on the tracker's site, for reading your ratio and stats there.",
    no_args_is_help=True,
)
tracker_app.add_typer(account_app, name="account")
browser_app = typer.Typer(
    help="How tm presents itself to tracker sites: User-Agent and Accept-Language.",
    no_args_is_help=True,
)
tracker_app.add_typer(browser_app, name="browser")
flaresolverr_app = typer.Typer(
    help="FlareSolverr, for tracker sites behind a bot check (Cloudflare).",
    no_args_is_help=True,
)
tracker_app.add_typer(flaresolverr_app, name="flaresolverr")
app.add_typer(tracker_app, name="tracker")

prowlarr_app = typer.Typer(help="The Prowlarr server.", no_args_is_help=True)
app.add_typer(prowlarr_app, name="prowlarr")


# ── Trackers ─────────────────────────────────────────────────────────────


@tracker_app.command("list")
def list_trackers(ctx: typer.Context) -> None:
    """List trackers with their aggregates."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            trackers = await store.list_trackers()
        rows = [
            [
                k.slug,
                truncate(k.name, 28),
                str(k.torrents),
                format_bytes(k.size_bytes),
                format_bytes(k.uploaded),
                str(k.at_risk),
                str(k.breached),
                "yes" if k.policy and k.policy.tracked else "no",
            ]
            for k in trackers
        ]
        render(
            state.output,
            ["SLUG", "NAME", "TORRENTS", "SIZE", "UPLOADED", "AT RISK", "BREACHED", "POLICY"],
            rows,
            [as_json(k) for k in trackers],
        )

    run(body)


@tracker_app.command("show")
def show_tracker(ctx: typer.Context, slug: Annotated[str, typer.Argument()]) -> None:
    """Show one tracker in full."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            tracker = await store.get_tracker(slug)
            categories = await store.categories(tracker.id)
        if state.output == "json":
            render(
                state.output,
                [],
                [],
                {**as_json(tracker), "categories": [as_json(c) for c in categories]},
            )
            return
        typer.echo(f"{tracker.name} ({tracker.slug})")
        typer.echo(f"  site:       {tracker.site_url or '-'}")
        typer.echo(f"  hosts:      {', '.join(tracker.hosts) or '-'}")
        typer.echo(f"  torrents:   {tracker.torrents} ({format_bytes(tracker.size_bytes)})")
        typer.echo(f"  uploaded:   {format_bytes(tracker.uploaded)}")
        typer.echo(f"  at risk:    {tracker.at_risk}   breached: {tracker.breached}")
        typer.echo(f"  categories: {len(categories)}")
        typer.echo(
            f"  library:    {tracker.allowed_subcategories} subcategories allowed, "
            f"{tracker.ignored_subcategories} ignored"
        )
        if tracker.policy and tracker.policy.tracked:
            p = tracker.policy
            typer.echo(
                f"  policy:     min_ratio={p.min_ratio} min_seed_time={p.min_seed_time} "
                f"hnr_window={p.hnr_window} require_both={p.require_both}"
            )

    run(body)


@tracker_app.command("add")
def add_tracker(
    ctx: typer.Context,
    slug: Annotated[str, typer.Argument()],
    name: Annotated[str, typer.Option("--name")] = "",
    site_url: Annotated[str, typer.Option("--site-url")] = "",
    host: Annotated[
        list[str] | None, typer.Option("--host", help="announce host; repeatable")
    ] = None,
) -> None:
    """Add a tracker Prowlarr does not index."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            tracker_id = await store.upsert_tracker(
                Tracker(slug=slug, name=name or slug, site_url=site_url)
            )
            for entry in host or []:
                await store.add_tracker_host(tracker_id, entry)
        typer.echo(f"added tracker {slug}")

    run(body)


@tracker_app.command("remove")
def remove_tracker(ctx: typer.Context, slug: Annotated[str, typer.Argument()]) -> None:
    """Remove a tracker. Its torrents keep existing, unattributed."""
    state = state_of(ctx)
    confirm(state, f"Remove tracker {slug}?")

    async def body() -> None:
        async with open_store(state.cfg) as store:
            await store.delete_tracker(slug)
        typer.echo(f"removed tracker {slug}")

    run(body)


@tracker_app.command("unattributed")
def unattributed(ctx: typer.Context) -> None:
    """Announce hosts with no tracker, and how many torrents wait on them."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            hosts = await store.unattributed_hosts()
        rows = [[h.host, str(h.torrents)] for h in hosts]
        render(
            state.output,
            ["HOST", "TORRENTS"],
            rows,
            [{"host": h.host, "torrents": h.torrents} for h in hosts],
        )

    run(body)


# ── Policy ───────────────────────────────────────────────────────────────


@policy_app.command("set")
def set_policy(
    ctx: typer.Context,
    slug: Annotated[str, typer.Argument()],
    min_ratio: Annotated[float | None, typer.Option("--min-ratio")] = None,
    min_seed_time: Annotated[int | None, typer.Option("--min-seed-time", help="seconds")] = None,
    hnr_window: Annotated[int | None, typer.Option("--hnr-window", help="seconds")] = None,
    target_ratio: Annotated[float | None, typer.Option("--target-ratio")] = None,
    max_active: Annotated[int | None, typer.Option("--max-active")] = None,
    require_both: Annotated[
        bool, typer.Option("--require-both", help="ratio AND seed time, not either")
    ] = False,
    notes: Annotated[str, typer.Option("--notes")] = "",
) -> None:
    """Set a tracker's obligations. Most trackers mean "ratio OR seed time"."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            tracker = await store.get_tracker(slug)
            await store.set_policy(
                tracker.id,
                Policy(
                    min_ratio=min_ratio,
                    min_seed_time=min_seed_time,
                    hnr_window=hnr_window,
                    target_ratio=target_ratio,
                    max_active=max_active,
                    require_both=require_both,
                    notes=notes,
                ),
            )
        typer.echo(f"policy set for {slug}")

    run(body)


# ── Hosts ────────────────────────────────────────────────────────────────


@hosts_app.command("add")
def add_host(
    ctx: typer.Context,
    slug: Annotated[str, typer.Argument()],
    host: Annotated[str, typer.Argument()],
) -> None:
    """Bind an announce host to a tracker, re-attributing its torrents."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            tracker = await store.get_tracker(slug)
            await store.add_tracker_host(tracker.id, host)
        typer.echo(f"{host} -> {slug}")

    run(body)


@hosts_app.command("remove")
def remove_host(ctx: typer.Context, host: Annotated[str, typer.Argument()]) -> None:
    """Unbind an announce host."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            await store.remove_tracker_host(host)
        typer.echo(f"removed host {host}")

    run(body)


# ── Library subcategories ────────────────────────────────────────────────


@subcategories_app.command("list")
def list_subcategories(ctx: typer.Context, slug: Annotated[str, typer.Argument()]) -> None:
    """Every library subcategory with this tracker's answer for it. Unset
    ones are not counted in the library's WITH / IGNORED / WITHOUT, unless
    the content is already on the tracker."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            tracker = await store.get_tracker(slug)
            subs = await store.tracker_subcategories(tracker.id)
        render(
            state.output,
            ["PATH", "NAME", "KIND", "STATE"],
            [[s.path, f"{s.category} / {s.name}", s.kind, s.state] for s in subs],
            [as_json(s) for s in subs],
        )

    run(body)


@subcategories_app.command("set")
def set_subcategories(
    ctx: typer.Context,
    slug: Annotated[str, typer.Argument()],
    to: Annotated[str, typer.Argument(metavar="STATE", help=" | ".join(TRACKER_STATES))],
    refs: Annotated[
        list[str],
        typer.Argument(
            metavar="CATEGORY...",
            help="subcategory paths or ids; a top-level category stands for all of its subcategories",
        ),
    ],
) -> None:
    """Set this tracker's answer for some subcategories; the rest keep theirs."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            tracker = await store.get_tracker(slug)
            ids: list[int] = []
            for ref in refs:
                category = await store.resolve_category(ref)
                ids += [c.id for c in category.children] if category.parent == 0 else [category.id]
            subs = await store.set_tracker_subcategories(tracker.id, dict.fromkeys(ids, to))
        changed = [s.path for s in subs if s.id in ids]
        typer.echo(f"{slug}: {to} for {', '.join(changed) or 'nothing'}")

    run(body)


@tracker_app.command("retire")
def retire_tracker(
    ctx: typer.Context,
    slug: Annotated[str, typer.Argument()],
    undo: Annotated[bool, typer.Option("--undo", help="count it again")] = False,
) -> None:
    """Mark a tracker gone for good: its torrents are no live copy, and the
    library leaves it out of WITH / IGNORED / WITHOUT."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            tracker = await store.get_tracker(slug)
            await store.set_tracker_retired(tracker.id, not undo)
        typer.echo(f"{slug}: {'active' if undo else 'retired'}")

    run(body)


# ── How tm presents itself to sites ──────────────────────────────────────


UserAgentOption = Annotated[
    str,
    typer.Option("--user-agent", help="empty for tm's own; copy your browser's to look like it"),
]
PresetOption = Annotated[
    str,
    typer.Option("--preset", help=f"a browser's User-Agent: {' | '.join(PRESETS)}"),
]
LanguageOption = Annotated[
    str, typer.Option("--accept-language", help="e.g. fr-FR,fr;q=0.9,en;q=0.8")
]
HeaderOption = Annotated[
    list[str] | None,
    typer.Option("--header", "-H", help="an extra header, Name: value; repeatable"),
]


def _identity(
    user_agent: str, preset: str, accept_language: str, header: list[str] | None
) -> SiteIdentity:
    if preset and preset not in PRESETS:
        raise typer.BadParameter(f"expected one of {', '.join(PRESETS)}", param_hint="--preset")
    return SiteIdentity(
        user_agent=PRESETS[preset] if preset else user_agent,
        accept_language=accept_language,
        extra_headers="\n".join(header or []),
    )


def _show_identity(state: Any, identity: SiteIdentity, extra: dict[str, Any]) -> None:
    headers = headers_for(identity)
    if state.output == "json":
        render(
            state.output,
            [],
            [],
            {**extra, **as_json(identity), "headers": list(headers.items())},
        )
        return
    for key, value in extra.items():
        typer.echo(f"{key + ':':<17}{value}")
    typer.echo(f"user agent:      {identity.user_agent or USER_AGENT + " (tm's own)"}")
    typer.echo(f"accept language: {identity.accept_language or '-'}")
    typer.echo("headers sent:")
    for name, value in headers.items():
        typer.echo(f"  {name}: {value}")


@browser_app.command("show")
def show_browser(ctx: typer.Context) -> None:
    """How tm presents itself to tracker sites: the identity, and the
    headers its first request to a site carries, in order."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            identity = await store.site_identity()
        _show_identity(state, identity, {})

    run(body)


@browser_app.command("set")
def set_browser(
    ctx: typer.Context,
    user_agent: UserAgentOption = "",
    preset: PresetOption = "",
    accept_language: LanguageOption = "",
    header: HeaderOption = None,
) -> None:
    """Set how tm presents itself to tracker sites — all of it: what is not
    given is cleared. A tracker with an identity of its own keeps it."""
    state = state_of(ctx)
    identity = _identity(user_agent, preset, accept_language, header)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            saved = await store.set_site_identity(identity)
        typer.echo(f"user agent: {saved.user_agent or USER_AGENT + " (tm's own)"}")
        if saved.extra_headers:
            typer.echo(f"extra headers: {len(saved.extra_headers.splitlines())}")

    run(body)


# ── FlareSolverr ─────────────────────────────────────────────────────────


@flaresolverr_app.command("show")
def show_flaresolverr(ctx: typer.Context) -> None:
    """Where FlareSolverr answers."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            url = await store.flaresolverr_url()
        typer.echo(url or "not set")

    run(body)


@flaresolverr_app.command("set")
def set_flaresolverr(
    ctx: typer.Context,
    url: Annotated[str, typer.Argument(help="e.g. http://flaresolverr:8191; empty to unset")],
) -> None:
    """Set where FlareSolverr answers, after checking one does."""
    state = state_of(ctx)

    async def body() -> None:
        version = ""
        if url.strip():
            solver = FlareSolverr(normalise_site_url(url))
            try:
                version = await solver.version()
            finally:
                await solver.aclose()
        async with open_store(state.cfg) as store:
            saved = await store.set_flaresolverr_url(url)
        typer.echo(f"FlareSolverr {version} at {saved}" if saved else "FlareSolverr unset")

    run(body)


# ── Your account on the site ─────────────────────────────────────────────


@account_app.command("show")
def show_account(ctx: typer.Context, slug: Annotated[str, typer.Argument()]) -> None:
    """Where and how tm logs in, and how the last reading went."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            tracker = await store.get_tracker(slug)
            account = await store.get_tracker_account(tracker.id)
        if state.output == "json":
            render(state.output, [], [], as_json(account))
            return
        typer.echo(f"{tracker.name}: {account.engine} at {account.base_url}")
        typer.echo(
            f"  login:   {account.auth}"
            + (f" as {account.username}" if account.username else "")
            + (" via FlareSolverr" if account.via_flaresolverr else "")
            + ("" if account.enabled else " (disabled)")
        )
        typer.echo(
            f"  read:    {format_ago(account.last_success_at) if account.last_success_at else 'never'}"
        )
        if account.last_error:
            typer.echo(f"  error:   {account.last_error}")

    run(body)


@account_app.command("set")
def set_account(
    ctx: typer.Context,
    slug: Annotated[str, typer.Argument()],
    engine: Annotated[str, typer.Option("--engine", help=" | ".join(ENGINE_AUTHS))],
    auth: Annotated[
        str,
        typer.Option(
            "--auth", help="api_key or password (Gazelle); password or cookie (UNIT3D, XBTIT)"
        ),
    ],
    url: Annotated[
        str, typer.Option("--url", help="the site; defaults to the tracker's site URL")
    ] = "",
    username: Annotated[str, typer.Option("--username", "-u")] = "",
    keep_secret: Annotated[
        bool, typer.Option("--keep-secret", help="keep the stored key, password or cookie")
    ] = False,
    disabled: Annotated[bool, typer.Option("--disabled", help="stored, but not read")] = False,
    flaresolverr: Annotated[
        bool,
        typer.Option(
            "--flaresolverr", help="go through FlareSolverr, for a site behind a bot check"
        ),
    ] = False,
) -> None:
    """Set the account tm logs in with. The API key, password or cookie is
    asked for — or read from stdin — never taken as an argument, where it
    would land in the shell history."""
    state = state_of(ctx)
    value = None
    if not keep_secret:
        label = {"api_key": "API key", "password": "Password", "cookie": "Session cookie"}.get(
            auth, "Secret"
        )
        value = (
            typer.prompt(label, hide_input=True)
            if sys.stdin.isatty()
            else sys.stdin.readline().rstrip("\n")
        )

    async def body() -> None:
        async with open_store(state.cfg) as store:
            tracker = await store.get_tracker(slug)
            account = await store.set_tracker_account(
                tracker.id,
                engine=engine,
                base_url=url or tracker.site_url,
                auth=auth,
                username=username,
                secret_value=value,
                enabled=not disabled,
                via_flaresolverr=flaresolverr,
            )
        typer.echo(f"{slug}: {account.engine} at {account.base_url}, {account.auth}")

    run(body)


@account_app.command("identity")
def account_identity(
    ctx: typer.Context,
    slug: Annotated[str, typer.Argument()],
    common: Annotated[
        bool, typer.Option("--common", help="go back to the common identity")
    ] = False,
    own: Annotated[
        bool,
        typer.Option(
            "--own", help="an identity of its own: tm's own User-Agent unless one is given"
        ),
    ] = False,
    user_agent: UserAgentOption = "",
    preset: PresetOption = "",
    accept_language: LanguageOption = "",
    header: HeaderOption = None,
) -> None:
    """How this tracker's site is shown tm: the common identity (`tm tracker
    browser`) or one of its own. Without options, show it; with any, set
    the tracker's own — all of it, what is not given cleared."""
    state = state_of(ctx)
    setting = own or bool(user_agent or preset or accept_language or header)
    if common and setting:
        raise typer.BadParameter("--common takes no identity", param_hint="--common")
    identity = _identity(user_agent, preset, accept_language, header) if setting else None

    async def body() -> None:
        async with open_store(state.cfg) as store:
            tracker = await store.get_tracker(slug)
            account = await store.get_tracker_account(tracker.id)
            if common or setting:
                account = await store.set_account_identity(tracker.id, identity)
            shown = await store.identity_for(account)
        _show_identity(
            state, shown, {"identity": "its own" if account.identity is not None else "common"}
        )

    run(body)


@account_app.command("remove")
def remove_account(ctx: typer.Context, slug: Annotated[str, typer.Argument()]) -> None:
    """Forget the account and its session. Readings already taken stay."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            tracker = await store.get_tracker(slug)
            await store.delete_tracker_account(tracker.id)
        typer.echo(f"{slug}: account removed")

    run(body)


@account_app.command("refresh")
def refresh_account(
    ctx: typer.Context,
    slug: Annotated[str, typer.Argument()],
    save_pages: Annotated[
        Path | None,
        typer.Option(
            "--save-pages",
            help="save every page the site answered into this directory, to see why a login "
            "fails; they can hold your passkey or RSS key, so keep them to yourself",
        ),
    ] = None,
) -> None:
    """Log in and read the stats now."""
    state = state_of(ctx)
    trace: Trace | None = [] if save_pages else None

    async def body() -> None:
        try:
            async with open_store(state.cfg) as store:
                tracker = await store.get_tracker(slug)
                stats = await SiteStats(store).refresh(tracker.id, trace=trace)
        finally:
            if save_pages is not None and trace is not None:
                _save_pages(save_pages, trace)
        _print_stats(state, [stats])

    run(body)


def _save_pages(directory: Path, trace: Trace) -> None:
    """Each response as NN-STATUS-path.html, in a directory only you can read."""
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o700)
    for i, (url, status, text) in enumerate(trace, 1):
        path = urlsplit(url).path.strip("/").replace("/", "_") or "home"
        name = f"{i:02d}-{status}-{re.sub(r'[^A-Za-z0-9._-]', '_', path)[:60]}.html"
        target = directory / name
        target.write_text(f"<!-- {url} -->\n{text}", encoding="utf-8")
        target.chmod(0o600)
    typer.echo(f"saved {len(trace)} pages in {directory}", err=True)


@tracker_app.command("download")
def download_torrent(
    ctx: typer.Context,
    slug: Annotated[str, typer.Argument()],
    torrent: Annotated[
        str, typer.Argument(help="its id on the site, or its …/torrents/<id> address")
    ],
    instance: Annotated[str, typer.Option("--instance", "-i", help="instance name or id")],
    category: Annotated[str, typer.Option("--category", "-c")] = "",
    tags: Annotated[str, typer.Option("--tags", help="comma separated")] = "",
    save_path: Annotated[str, typer.Option("--save-path")] = "",
    paused: Annotated[bool, typer.Option("--paused", help="add it stopped")] = False,
) -> None:
    """Download a torrent from the tracker's site with your account there,
    and add it to an instance. UNIT3D sites for now."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            tracker = await store.get_tracker(slug)
            target = await store.resolve_instance(instance)
            sites = SiteStats(store)
            fetched = await sites.fetch_torrent(tracker.id, torrent)
            pool = Pool()
            try:
                dispatcher = Dispatcher(store, pool, Hub(), state.cfg.actions, state.cfg.poll)
                result = await dispatcher.add(
                    AddRequest(
                        instance=target.id,
                        sources=[AddSource(name=fetched.name, data=fetched.data)],
                        category=category,
                        tags=[t.strip() for t in tags.split(",") if t.strip()],
                        save_path=save_path,
                        paused=paused,
                        actor="cli",
                        origin=f"tracker:{slug}#{fetched.torrent_id}",
                    )
                )
            finally:
                await pool.aclose()
        if state.output == "json":
            render(state.output, [], [], result.as_json())
        for item in result.added:
            typer.echo(f"added {item['name']} to {target.name}")
        for item in result.duplicates:
            typer.echo(f"already on {target.name}: {item['name']}")
        for item in result.failed:
            typer.echo(f"tm: {item['source']}: {item['error']}", err=True)
        if result.failed:
            raise typer.Exit(EXIT_FAILURE)

    run(body)


@tracker_app.command("stats")
def site_stats(
    ctx: typer.Context,
    slug: Annotated[str, typer.Argument()],
    limit: Annotated[int, typer.Option("--limit", "-n")] = 30,
) -> None:
    """Readings from the tracker's site, newest first."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            tracker = await store.get_tracker(slug)
            history = await store.site_stats_history(tracker.id, limit)
        _print_stats(state, history)

    run(body)


def _print_stats(state: Any, history: list[TrackerStats]) -> None:
    def size(value: int | None) -> str:
        return "-" if value is None else format_bytes(value)

    def number(value: float | int | None, digits: int = 2) -> str:
        return (
            "-"
            if value is None
            else f"{value:.{digits}f}"
            if isinstance(value, float)
            else str(value)
        )

    render(
        state.output,
        [
            "WHEN",
            "RATIO",
            "UPLOADED",
            "DOWNLOADED",
            "BUFFER",
            "BONUS",
            "SEEDING",
            "LEECHING",
            "H&R",
        ],
        [
            [
                format_ago(s.at),
                number(s.ratio),
                size(s.uploaded),
                size(s.downloaded),
                size(s.buffer),
                number(s.bonus, 0),
                number(s.seeding),
                number(s.leeching),
                number(s.hit_and_runs),
            ]
            for s in history
        ],
        [as_json(s) for s in history],
    )


# ── Prowlarr ─────────────────────────────────────────────────────────────


@prowlarr_app.command("set")
def set_prowlarr(
    ctx: typer.Context,
    url: Annotated[str, typer.Option("--url", help="base URL of the Prowlarr server")],
    api_key: Annotated[str, typer.Option("--api-key", help="read from stdin if '-'")] = "",
) -> None:
    """Configure Prowlarr. The key is verified before it is saved."""
    state = state_of(ctx)
    key = sys.stdin.readline().rstrip("\n") if api_key == "-" else api_key

    async def body() -> None:
        async with open_store(state.cfg) as store:
            if key:
                found = await Service(store).test(url, key)
                typer.echo(f"verified: {found} torrent indexer(s)")
            await store.set_prowlarr(ProwlarrConfig(base_url=url, api_key=key))
        typer.echo("prowlarr configured")

    run(body)


@prowlarr_app.command("status")
def prowlarr_status(ctx: typer.Context) -> None:
    """Show the stored configuration and the last sync result."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            cfg = await store.get_prowlarr()
        if state.output == "json":
            render(state.output, [], [], cfg.as_json())
            return
        typer.echo(f"url:        {cfg.base_url}")
        typer.echo(f"enabled:    {'yes' if cfg.enabled else 'no'}")
        typer.echo(
            f"api key:    {'set' if cfg.api_key else 'unreadable' if cfg.undecryptable else 'not set'}"
        )
        typer.echo(f"last sync:  {format_ago(cfg.last_sync_at)}")
        if cfg.last_error:
            typer.echo(f"last error: {cfg.last_error}")

    run(body)


@prowlarr_app.command("sync")
def sync_prowlarr(ctx: typer.Context) -> None:
    """Pull indexers, their announce hosts and their taxonomy."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            result = await Service(store).sync()
        if state.output == "json":
            render(state.output, [], [], result.as_json())
            return
        typer.echo(
            f"indexers={result.indexers} trackers={result.trackers} hosts={result.hosts} "
            f"categories={result.categories} skipped={result.skipped}"
        )
        for warning in result.warnings:
            typer.echo(f"  warning: {warning}", err=True)
        for failure in result.failed:
            typer.echo(f"  failed:  {failure.tracker}: {failure.error}", err=True)

    run(body)


@prowlarr_app.command("remove")
def remove_prowlarr(ctx: typer.Context) -> None:
    """Forget the Prowlarr configuration. Trackers keep their policies."""
    state = state_of(ctx)
    confirm(state, "Remove the Prowlarr configuration?")

    async def body() -> None:
        async with open_store(state.cfg) as store:
            await store.delete_prowlarr()
        typer.echo("prowlarr configuration removed")

    run(body)


@prowlarr_app.command("search")
def search(
    ctx: typer.Context,
    query: Annotated[str, typer.Argument(help="what to search for")] = "",
    tracker: Annotated[list[str] | None, typer.Option("--tracker", help="slug; repeatable")] = None,
    category: Annotated[list[int] | None, typer.Option("--cat", help="repeatable")] = None,
    limit: Annotated[int, typer.Option("--limit")] = 25,
) -> None:
    """Search across indexers, annotated with what you already hold."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            result = await Service(store).search(
                SearchRequest(
                    query=query,
                    trackers=tracker or [],
                    categories=category or [],
                    limit=limit,
                )
            )
        rows = [
            [
                truncate(item.title, 56),
                item.tracker.name or item.tracker.slug,
                format_bytes(item.size),
                str(item.seeders),
                "held"
                if item.local.present_on
                else ("candidate" if item.local.cross_seed_candidate else ""),
            ]
            for item in result.items
        ]
        render(
            state.output,
            ["TITLE", "TRACKER", "SIZE", "SEEDERS", "LOCAL"],
            rows,
            result.as_json(),
        )

    run(body)
