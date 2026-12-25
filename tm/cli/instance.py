"""``tm instance``: the qBittorrent servers being aggregated."""

from __future__ import annotations

import sys
from typing import Annotated

import typer

from tm.cli import EXIT_FAILURE, app
from tm.cli.common import as_json, confirm, open_store, run, state_of
from tm.cli.output import format_ago, format_bytes, render, truncate
from tm.models import Instance
from tm.qbit import Config as QbitConfig
from tm.qbit import Pool

instance_app = typer.Typer(help="Manage qBittorrent instances.", no_args_is_help=True)
app.add_typer(instance_app, name="instance")


@instance_app.command("list")
def list_instances(ctx: typer.Context) -> None:
    """List every configured instance."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            instances = await store.list_instances()
        rows = [
            [
                str(i.id),
                truncate(i.name, 24),
                truncate(i.base_url, 36),
                "yes" if i.enabled else "no",
                i.state + (" (key?)" if i.undecryptable else ""),
                str(i.torrents),
                format_bytes(i.size_bytes),
                format_ago(i.last_ok_at),
            ]
            for i in instances
        ]
        render(
            state.output,
            ["ID", "NAME", "URL", "ON", "STATE", "TORRENTS", "SIZE", "LAST OK"],
            rows,
            [as_json(i) for i in instances],
        )

    run(body)


@instance_app.command("add")
def add_instance(
    ctx: typer.Context,
    name: Annotated[str, typer.Option("--name", help="a short label")],
    url: Annotated[str, typer.Option("--url", help="base URL of the Web UI")],
    username: Annotated[str, typer.Option("--username", "-u")] = "",
    password: Annotated[str, typer.Option("--password", "-p", help="read from stdin if '-'")] = "",
    poll_interval: Annotated[
        int, typer.Option("--poll-interval", min=0, help="seconds; 0 = default")
    ] = 0,
    allowed_path: Annotated[list[str] | None, typer.Option("--allowed-path")] = None,
    tls_skip_verify: Annotated[bool, typer.Option("--tls-skip-verify")] = False,
    disabled: Annotated[bool, typer.Option("--disabled")] = False,
) -> None:
    """Add an instance."""
    state = state_of(ctx)
    if password == "-":
        password = sys.stdin.readline().rstrip("\n")

    async def body() -> None:
        async with open_store(state.cfg) as store:
            created = await store.create_instance(
                Instance(
                    name=name,
                    base_url=url,
                    username=username,
                    password=password,
                    enabled=not disabled,
                    poll_interval=poll_interval,
                    allowed_paths=allowed_path or [],
                    tls_skip_verify=tls_skip_verify,
                )
            )
        typer.echo(f"added instance {created.id} ({created.name})")

    run(body)


@instance_app.command("edit")
def edit_instance(
    ctx: typer.Context,
    ref: Annotated[str, typer.Argument(help="instance id or name")],
    name: Annotated[str, typer.Option("--name")] = "",
    url: Annotated[str, typer.Option("--url")] = "",
    username: Annotated[str, typer.Option("--username", "-u")] = "",
    password: Annotated[str, typer.Option("--password", "-p", help="read from stdin if '-'")] = "",
    enable: Annotated[bool | None, typer.Option("--enable/--disable")] = None,
    poll_interval: Annotated[
        int | None, typer.Option("--poll-interval", min=0, help="seconds; 0 = default")
    ] = None,
) -> None:
    """Change an instance. Omitted options are left alone."""
    state = state_of(ctx)
    if password == "-":
        password = sys.stdin.readline().rstrip("\n")

    async def body() -> None:
        async with open_store(state.cfg) as store:
            existing = await store.resolve_instance(ref)
            existing.name = name or existing.name
            existing.base_url = url or existing.base_url
            existing.username = username or existing.username
            # An empty password means "leave the stored one alone".
            existing.password = password
            if enable is not None:
                existing.enabled = enable
            if poll_interval is not None:
                existing.poll_interval = poll_interval
            await store.update_instance(existing)
        typer.echo(f"updated instance {ref}")

    run(body)


@instance_app.command("remove")
def remove_instance(
    ctx: typer.Context,
    ref: Annotated[str, typer.Argument(help="instance id or name")],
    purge_history: Annotated[
        bool, typer.Option("--purge-history", help="also delete samples, notes and rollups")
    ] = False,
) -> None:
    """Remove an instance. Its mirrored torrents go with it; the audit log stays."""
    state = state_of(ctx)
    confirm(state, f"Remove instance {ref} and its mirrored rows?")

    async def body() -> None:
        async with open_store(state.cfg) as store:
            existing = await store.resolve_instance(ref)
            await store.delete_instance(existing.id, purge_history=purge_history)
        typer.echo(f"removed instance {ref}")

    run(body)


@instance_app.command("test")
def test_instance(
    ctx: typer.Context, ref: Annotated[str, typer.Argument(help="instance id or name")]
) -> None:
    """Check that the credentials work for reads, not just for login."""
    state = state_of(ctx)

    async def body() -> None:
        async with open_store(state.cfg) as store:
            instance = await store.resolve_instance(ref)
            if instance.undecryptable:
                typer.echo(
                    f"tm: {instance.name}: stored password cannot be decrypted; re-enter it",
                    err=True,
                )
                raise typer.Exit(EXIT_FAILURE)
            pool = Pool()
            try:
                client = await pool.get(
                    instance.id,
                    QbitConfig(
                        base_url=instance.base_url,
                        username=instance.username,
                        password=instance.password,
                        tls_skip_verify=instance.tls_skip_verify,
                        timeout=state.cfg.poll.timeout.total_seconds(),
                    ),
                )
                await client.login()
                count = await client.torrent_count()
                api_version, app_version = client.versions
            finally:
                await pool.aclose()
        typer.echo(
            f"{instance.name}: ok — {count} torrent(s), "
            f"Web API {api_version or '?'}, qBittorrent {app_version or '?'}"
        )

    run(body)
