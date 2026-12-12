"""CLI for Hivegent host operations: serving, fetching models, migrating, reindexing, exporting, and resetting.

It acts on the configured data directory and database directly, with the
privileges of the host it runs on, and never over HTTP.
"""

from collections.abc import Awaitable, Callable
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import anyio
import anyio.to_thread
import typer

from .config import sanitize_user_id

__all__ = ["app"]

app = typer.Typer(
    help="Hivegent host operations: serve, dev, fetch, migrate, reindex, export, and reset.",
    no_args_is_help=True,
    pretty_exceptions_enable=False,
)


@app.callback()
def _main() -> None:
    """Configure logging once for every CLI command (the CLI entry point).

    The server worker configures itself in ``create_app`` instead, because
    uvicorn's ``--reload`` child runs the factory without ever entering this
    callback.
    """
    from .logging_config import configure_logging

    configure_logging()


@app.command()
def migrate() -> None:
    """Upgrade the configured database to the latest revision, such as in a maintenance window.

    Every start upgrades it too, and so does every command that runs alone,
    so this is for ad-hoc use only.  Like those, it first settles the
    workspace changes a crashed server left, verifies the schema after, never
    downgrades, and refuses while a server runs on the database.
    """
    _on_host(_nothing)
    typer.echo("The database is at the latest revision.")


@app.command()
def fetch() -> None:
    """Download the models of the installed pipelines and of local retrieval into the model cache.

    Runs every pipeline that downloads models once with the operator's options
    and loads the local embedding and rerank models, so a server reading the
    cache offline (``HF_HUB_OFFLINE``) finds them.  It touches no database and
    no data, and it reads only the model settings, so it runs without access
    to either and without the secrets of the rest, as the NixOS module does.
    """
    from .aio import both
    from .local_models import prepare_local_models
    from .pipelines import prepare_pipelines, shutdown_pools

    async def run() -> None:
        try:
            _ = await both(prepare_pipelines(), prepare_local_models())
        finally:
            shutdown_pools()

    anyio.run(run)


async def _nothing() -> None:
    """Do nothing beyond what every command running alone does first."""


def _on_host[T](run: Callable[[], Awaitable[T]], *, exclusive: bool = True) -> T:
    """Run *run* on the configured database, ending the command with exit status 1 on a refusal.

    An *exclusive* command runs only while no server does, after preparing
    the data as a start does (:func:`~hivegent.preparation.prepare_data`).
    """
    from .db import engine_lifespan
    from .db.engine import ServerRunning, exclusive_storage
    from .preparation import prepare_data
    from .tools.changes import ChangeRefused

    async def hosted() -> T:
        async with engine_lifespan():
            if not exclusive:
                return await run()

            async with exclusive_storage():
                await prepare_data()

                return await run()

    try:
        return anyio.run(hosted)
    except (ServerRunning, ValueError, FileExistsError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    except ChangeRefused as exc:
        typer.echo(exc.detail, err=True)
        raise typer.Exit(1) from exc


@app.command()
def reindex(
    workspace: Annotated[
        str | None,
        typer.Option(
            help="Key of the one workspace to reindex, such as 'user:alice' or 'global'."
        ),
    ] = None,
) -> None:
    """Chunk and embed the documents afresh, reusing no vector, such as to recover a workspace.

    The index follows the options of its chunkers and its embedding model by
    itself, and an update whose code chunks or embeds otherwise ships a
    migration that clears the stamps, so this is for ad-hoc use only.  It
    refuses while a server runs on the database, which then starts with the
    index complete, and exits with status 1 when a document could not be
    indexed, whose error the log names.
    """
    failed = _on_host(lambda: _reindex(workspace))

    if failed:
        typer.echo(f"{failed} documents could not be indexed, see the log.", err=True)
        raise typer.Exit(1)

    typer.echo("Reindexed every document.")


async def _reindex(workspace: str | None) -> int:
    """Reindex *workspace*, or every one, as a start would reconcile it, returning the documents left unindexed."""
    from .pipelines import shutdown_pools
    from .reconcile import reindex
    from .sources.sync import prune_sources
    from .store import HostGrant

    try:
        # As a start does, so no mirror without its source is indexed.
        await prune_sources()

        return await reindex(HostGrant(), workspace)
    finally:
        shutdown_pools()


async def _export(owner: str, output: Path, *, force: bool) -> None:
    """Write everything the user *owner* owns to *output* atomically (:func:`~hivegent.server.export.build_export`).

    Raises:
        FileExistsError: For an existing *output* without *force*.
        ValueError: For an unknown user.
    """
    from exar.helpers import atomic_write

    from .db.users import user_exists
    from .server.export import ExportPart, build_export
    from .store import User

    if output.exists() and not force:
        raise FileExistsError(f"{output} exists, pass --force to replace it.")

    user = User(id=sanitize_user_id(owner))

    if not await user_exists(user.id):
        raise ValueError(f"Unknown user: {owner!r}")

    with await build_export(user, frozenset(ExportPart)) as spool:
        await anyio.to_thread.run_sync(
            atomic_write, output, iter(lambda: spool.read(1 << 20), b"")
        )


@app.command()
def export(
    owner: Annotated[str, typer.Argument(help="The id of the user to export.")],
    output: Annotated[
        Path, typer.Argument(help="The ZIP archive to write.", dir_okay=False)
    ],
    force: Annotated[
        bool, typer.Option("--force", "-f", help="Replace an existing archive")
    ] = False,
) -> None:
    """Export everything one user owns as a ZIP archive, such as to answer a request for their data.

    It only reads, so it runs beside a server, and writes the archive whole
    or not at all.  Users export their own data in the UI, in parts or all at once.
    """
    _on_host(lambda: _export(owner, output, force=force), exclusive=False)
    typer.echo(f"Exported {owner} to {output}.")


class ResetTarget(StrEnum):
    """What ``hivegent reset`` wipes."""

    WORKSPACE = "workspace"
    DATABASE = "database"
    FACTORY = "factory"
    USER = "user"
    GROUP = "group"
    SOURCES = "sources"


_OWNED = frozenset({ResetTarget.USER, ResetTarget.GROUP})


async def _reset_owner(target: ResetTarget, owner: str) -> None:
    """Wipe everything the user or group *owner* owns.

    A user loses their workspace, skills, conversations, memory, and identity
    row, which a later sign-in creates again, a group its workspace and
    skills.  The user is built here with no groups
    or roles, as the operator acts on the host and the token that would carry
    them is never held.
    """
    from .db.groups import list_group_ids
    from .db.users import user_exists
    from .server.common import delete_scope_data, delete_user_data
    from .skills import LibraryGrant, library
    from .store import GroupScope, HostGrant, User
    from .workspace import Gateway

    gateway = Gateway.for_host()

    if target is ResetTarget.GROUP:
        granted = LibraryGrant(HostGrant().workspace(GroupScope(owner)))
        # A group's row only comes with its first document, its libraries on disk.
        folders = (granted.store.path, library(granted.scope).path)

        if not any(folder.exists() for folder in folders) and (
            owner not in await list_group_ids()
        ):
            raise ValueError(f"Unknown group: {owner!r}")

        await delete_scope_data(granted, gateway=gateway)
        return

    user = User(id=sanitize_user_id(owner))

    if not await user_exists(user.id):
        raise ValueError(f"Unknown user: {owner!r}")

    await delete_user_data(user, gateway=gateway)


async def _reset(target: ResetTarget, owner: str | None) -> None:
    """Wipe *target* in the configured data directory and database."""
    from .config import settings
    from .conversation_files import reset_conversation_files
    from .db.sources import prune_sources
    from .db.users import delete_all_identities
    from .db.workspaces import delete_all_workspaces
    from .files import remove_path
    from .skills import remove_skills_root
    from .workspace import delete_workspace_root

    if owner is not None:
        await _reset_owner(target, owner)
        return

    if target is ResetTarget.SOURCES:
        from .sources.sync import prune_sources as drop_unconfigured

        await drop_unconfigured(keep_held=False)
        return

    if target is not ResetTarget.DATABASE:
        await delete_workspace_root()

    if target is ResetTarget.FACTORY:
        await remove_skills_root()

    await delete_all_workspaces()
    # Their mirrors' rows went, so every source syncs afresh into an empty mirror.
    _ = await prune_sources((), keep_held=False)
    await anyio.to_thread.run_sync(remove_path, settings.data_dir / "sources")

    if target is not ResetTarget.WORKSPACE:
        await reset_conversation_files()
        await delete_all_identities()


@app.command()
def reset(
    target: Annotated[
        ResetTarget,
        typer.Argument(
            help="'workspace' drops every file and document, 'database' every "
            "user, group, and conversation, 'factory' both and every skill, "
            "'user' and 'group' everything one user or group owns, "
            "'sources' every source no longer configured with its mirror, "
            "also one the boot keeps for the files its source lost."
        ),
    ],
    owner: Annotated[
        str | None,
        typer.Argument(help="The id of the user or group to wipe, for those alone."),
    ] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Skip confirmation")] = False,
) -> None:
    """Wipe data on this host that no HTTP route wipes for anyone but its owner.

    Runs against the configured data directory and database directly, after
    preparing them as a start does, and refuses while a server runs on that
    database, whose caches and open streams would outlive the wipe.
    'database' deletes every workspace row, which takes every document and
    chunk along, and cascades from users and groups to memory and
    conversations, but leaves the workspace files, which reconciliation then
    indexes again.  Users wipe their own data in the UI.
    """
    if (owner is None) == (target in _OWNED):
        typer.echo(
            "Name the id of a 'user' or 'group' wipe, and of no other.", err=True
        )
        raise typer.Exit(1)

    what = f"{target} {owner}" if owner is not None else f"the {target}"

    if not yes and not typer.confirm(f"Irreversibly reset {what}?"):
        raise typer.Abort()

    _on_host(lambda: _reset(target, owner))

    typer.echo(f"Reset {what}.")


Port = Annotated[int, typer.Option("--port", "-p", help="Port to bind to")]
Reload = Annotated[bool, typer.Option("--reload", "-r", help="Enable auto-reload")]


@app.command()
def serve(
    host: Annotated[
        str, typer.Option("--host", "-h", help="Host to bind to")
    ] = "127.0.0.1",
    port: Port = 8000,
    reload: Reload = False,
) -> None:
    """Start the Hivegent API server, which refuses to start without an issuer."""
    _run("create_app", host, port, reload)


@app.command()
def dev(port: Port = 8000, reload: Reload = False) -> None:
    """Start the API server on the loopback address, every caller acting as the development user.

    It validates no token and refuses to start with an issuer, so a deployment,
    which runs ``serve``, never has the development user.
    """
    _run("create_dev_app", "127.0.0.1", port, reload)


def _run(factory: str, host: str, port: int, reload: bool) -> None:
    import uvicorn

    uvicorn.run(
        f"hivegent.server:{factory}",
        factory=True,
        host=host,
        port=port,
        reload=reload,
        reload_dirs=str(Path(__file__).parent) if reload else None,
        # No uvicorn dictConfig: its loggers propagate to the root handler
        # installed by configure_logging, so access/error lines share the app's
        # format instead of uvicorn's own.
        log_config=None,
        timeout_keep_alive=300,
        # Must stay below the stop timeout of systemd and Compose so uvicorn force-closes
        # and runs lifespan teardown before the supervisor resorts to SIGKILL.
        timeout_graceful_shutdown=30,
    )


if __name__ == "__main__":
    app()
