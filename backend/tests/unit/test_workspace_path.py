"""Unit tests for canonical workspace-path resolution and its permission boundary."""

from pathlib import Path

import pytest
from fastapi import HTTPException

from hivegent.server.common import resolve_workspace_path
from hivegent.store import (
    AccessDenied,
    GlobalScope,
    GroupScope,
    HostGrant,
    User,
    UserScope,
    WritableWorkspace,
)

_USER = User(
    id="alice",
    read_groups=frozenset({"readers"}),
    write_groups=frozenset({"team"}),
)


@pytest.mark.parametrize(
    ("path", "scope", "local"),
    [
        ("~/docs/report.md", UserScope("alice"), "docs/report.md"),
        ("~", UserScope("alice"), ""),
        ("@team/docs/report.md", GroupScope("team"), "docs/report.md"),
        ("@team", GroupScope("team"), ""),
        ("@readers/x.md", GroupScope("readers"), "x.md"),
    ],
)
def test_a_scope_prefix_resolves_to_its_workspace(
    path: str, scope: UserScope | GroupScope, local: str
) -> None:
    assert resolve_workspace_path(_USER, path) == (
        HostGrant().workspace(scope),
        local,
    )


@pytest.mark.parametrize(
    ("path", "write", "status"),
    [
        ("report.md", False, 400),
        ("@secret/x.md", False, 403),
        ("@readers/x.md", True, 403),
        ("/srv/a.md", True, 403),
    ],
)
def test_a_path_without_the_grant_is_refused(
    path: str, write: bool, status: int
) -> None:
    with pytest.raises(HTTPException) as exc:
        resolve_workspace_path(_USER, path, write=write)

    assert exc.value.status_code == status


def test_workspaces_carry_the_token_grant_in_scope_order() -> None:
    assert [(s.store_key, s.writable) for s in _USER.workspaces()] == [
        ("user:alice", True),
        ("group:readers", False),
        ("group:team", True),
        ("global", False),
    ]
    assert [s.store_key for s in _USER.workspaces(writable=True)] == [
        "user:alice",
        "group:team",
    ]


def test_a_service_sees_the_global_workspace_alone() -> None:
    bot = User(
        id="bot",
        write_groups=frozenset({"team"}),
        roles=frozenset({"admin"}),
        kind="service",
    )

    assert bot.scopes() == (GlobalScope(),)
    assert not bot.roles and not bot.write_groups
    assert bot.workspaces(writable=True) == ()

    with pytest.raises(AccessDenied):
        _ = bot.home


def test_locate_refuses_a_symlink_out_of_the_workspace(data_dir: Path) -> None:
    other = HostGrant().workspace(UserScope("bob")).path
    other.mkdir(parents=True, exist_ok=True)
    (other / "secret.md").write_text("bob's")
    workspace = _USER.home.path
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "link.md").symlink_to(other / "secret.md")
    (workspace / "own.md").write_text("alice's")

    assert _USER.home.locate("link.md") is None
    assert _USER.home.locate("../user:bob/secret.md") is None
    assert _USER.home.locate("own.md") == workspace.resolve() / "own.md"


def test_a_read_grant_is_refused_as_writable() -> None:
    for prefix in ("@readers", "/srv"):
        with pytest.raises(AccessDenied):
            _ = _USER.workspace(prefix, writable=True)

    assert isinstance(_USER.workspace("@team", writable=True), WritableWorkspace)
