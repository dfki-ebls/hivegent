"""The principal's grants at construction and across surfaces."""

import ast
from collections.abc import Iterator
from contextlib import aclosing
from functools import partial
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastmcp.server.auth import AccessToken

import hivegent
from hivegent import auth
from hivegent.agents import UserDeps
from hivegent.config import settings
from hivegent.config.integrations import SourceSettings
from hivegent.jobs import FeedReady, JobManager
from hivegent.mcp import adapter
from hivegent.server.common import resolve_workspace
from hivegent.store import AccessDenied, parse_scope

_SRC = Path(hivegent.__file__).parent
_BUILDERS = {
    # The host operator wiping a user acts through `hivegent reset`, with no token.
    "User": {"auth.py", "cli.py"},
    # The host acts for itself in the CLI, at startup, in a source's sync job,
    # and for an admin's reindex, never for a request.
    "HostGrant": {
        "cli.py",
        "server/app.py",
        "server/routes/admin.py",
        "sources/sync.py",
    },
    # A run reaches what its deps name, a REST read what its user sees.
    "Reach": {"agents/common.py", "server/routes/cases.py"},
}


def _constructions() -> Iterator[tuple[str, str]]:
    """Each call of a guarded name, with its module."""
    for path in _SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(), path)):
            if not isinstance(node, ast.Call):
                continue

            match node.func:
                case ast.Name(id=name) | ast.Attribute(attr=name) if name in _BUILDERS:
                    yield name, path.relative_to(_SRC).as_posix()
                case _:
                    pass


def test_access_grants_have_known_builders() -> None:
    """A `User` comes only from authentication, the host's grant only from the host."""
    assert {
        (name, module)
        for name, module in _constructions()
        if module not in _BUILDERS[name]
    } == set()


@pytest.mark.usefixtures("data_dir")
@pytest.mark.parametrize(
    ("subject", "groups", "roles", "grants"),
    [
        ("alice", [], [], {"user:alice": True, "global": False}),
        (
            "bob",
            ["team:read"],
            [],
            {
                "user:bob": True,
                "group:team": False,
                "global": False,
                "source:wiki": False,
            },
        ),
        (
            "alice",
            ["team:write"],
            [],
            {
                "user:alice": True,
                "group:team": True,
                "global": False,
                "source:wiki": False,
            },
        ),
        ("root", [], ["admin"], {"user:root": True, "global": True}),
        ("bridge", ["team:write"], ["admin"], {"global": False}),
    ],
)
async def test_grants_across_surfaces(
    subject: str,
    groups: list[str],
    roles: list[str],
    grants: dict[str, bool],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every surface sees the same grants, narrowed by principal kind and run mode."""
    wiki = SourceSettings.model_validate(
        {"connector": "memory", "url": "https://cloud.test/dav/", "groups": ["team"]}
    )
    monkeypatch.setitem(settings.sources, "wiki", wiki)
    identify = partial(auth.user_from_claims, service_client_id="bridge")
    monkeypatch.setattr(adapter, "user_from_claims", identify)
    client = "bridge" if subject == "bridge" else "app"
    token = AccessToken(
        token="test",
        client_id=client,
        scopes=[],
        claims={"sub": subject, "azp": client, "groups": groups, "roles": roles},
    )
    user = identify(token.claims)
    reader = UserDeps(user, "read")
    assert {s.store_key: s.writable for s in reader.reach.stores} == grants
    assert reader.writable_roots() == ()

    jobs = JobManager()

    if client == "bridge":
        with pytest.raises(HTTPException) as exc:
            await auth.get_current_user(user)

        assert exc.value.status_code == 403

        with pytest.raises(AccessDenied):
            await adapter.token_user(token)

        with pytest.raises(AccessDenied):
            jobs.list_jobs(user)

        return

    person = await auth.get_current_user(user)
    prefixes = {key: parse_scope(key).prefix for key in grants}

    for key, writable in grants.items():
        prefix = prefixes[key]
        store = resolve_workspace(person, prefix, write=writable)
        assert (store.store_key, store.writable) == (key, writable)

        if not writable:
            with pytest.raises(HTTPException) as exc:
                resolve_workspace(person, prefix, write=True)

            assert exc.value.status_code == 403

    mcp = (await adapter._context(adapter.token_user, token)).deps
    writes = {key for key, writable in grants.items() if writable}

    for deps in (UserDeps(user, "interactive"), UserDeps(user, "write"), mcp):
        assert {mount.target for mount in deps.mounts()} == set(prefixes.values())
        roots = deps.writable_roots()
        assert {root.store_key for root in roots} == writes
        assert all(
            deps.asks(root.policy) == (deps.mode == "interactive") for root in roots
        )

    assert mcp.mode == "interactive"
    topics: set[str] = set()

    async with aclosing(jobs.subscribe(person)) as feed:
        assert isinstance(await anext(feed), FeedReady)
        jobs.notify(topics.update)

    assert topics == grants.keys()
