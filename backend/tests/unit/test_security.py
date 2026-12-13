"""Tests for SSRF-sensitive networking helpers and auth guards."""

from collections.abc import Callable
from pathlib import Path

import httpcore2
import httpx2
import pytest
from fastapi import FastAPI
from pydantic import HttpUrl, SecretStr, ValidationError
from starlette.responses import PlainTextResponse
from starlette.testclient import TestClient

from hivegent import security
from hivegent.config import model_settings
from hivegent.config.llm import LlmModelSettings, LlmSettings
from hivegent.llm_config import aux_llm, chat_llm
from hivegent.security import (
    OperatorRoutes,
    OperatorUrl,
    UrlPolicy,
    create_confined_client,
    create_operator_client,
    create_safe_async_client,
)
from hivegent.server.no_store import NoStoreMiddleware
from hivegent.types import ChatRequest, Preferences
from tests.conftest import Configure
from tests.helpers import catalog

ISSUER = "https://auth.example.com"


def test_safe_async_client_requires_egress_proxy() -> None:
    """An untrusted client cannot silently fall back to direct networking."""
    with pytest.raises(ValueError, match="egress proxy"):
        create_safe_async_client(
            policy=UrlPolicy(allow_hosts=("example.com",)),
            proxy_url="",
            timeout=1.0,
        )


async def test_safe_async_client_checks_every_redirect_hop() -> None:
    """The host policy runs on each hop, so an allowed URL cannot redirect out."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(302, headers={"Location": "https://evil.example/final"})

    async with create_safe_async_client(
        policy=UrlPolicy(allow_hosts=("safe.example",)),
        proxy_url="http://127.0.0.1:4750",
        timeout=1.0,
        follow_redirects=True,
        transport=httpx2.MockTransport(handler),
    ) as client:
        with pytest.raises(security.UnsafeUrlError, match="allowlist"):
            await client.get("https://safe.example/start")


async def test_operator_client_keeps_no_cookies() -> None:
    """A client shared across callers never hands one caller's session to another."""
    seen: list[str | None] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.headers.get("cookie"))

        return httpx2.Response(200, headers={"set-cookie": "sid=1; Path=/"})

    client = create_operator_client(
        [OperatorUrl("https://crm.test/mcp")],
        timeout=httpx2.Timeout(1),
        headers={},
        routes=OperatorRoutes(),
    )
    client._transport = httpx2.MockTransport(handler)

    for _ in range(2):
        _ = await client.get("https://crm.test/mcp")

    assert seen == [None, None]


ROUTES = OperatorRoutes(
    proxy_url="http://proxy.test:4750",
    direct_hosts=frozenset({"auth.localhost", "llm.test"}),
    unix_sockets={"llm.test": Path("/run/llm.sock")},
)


@pytest.mark.parametrize(
    "create",
    [
        lambda: create_operator_client(
            [
                OperatorUrl("https://llm.test/v1"),
                OperatorUrl("http://auth.localhost:8081/"),
                OperatorUrl("https://other.auth.localhost/"),
            ],
            timeout=httpx2.Timeout(1),
            headers={},
            routes=ROUTES,
        ),
        lambda: create_confined_client(
            policy=UrlPolicy(allow_hosts=("*",)), timeout=1, auth=None, routes=ROUTES
        ),
    ],
)
def test_operator_clients_route_by_exact_host(
    create: Callable[[], httpx2.AsyncClient],
) -> None:
    """Only exact hosts bypass the proxy, and unix sockets take priority."""
    client = create()
    proxied = client._transport_for_url(httpx2.URL("https://other.auth.localhost/"))
    direct = client._transport_for_url(httpx2.URL("http://auth.localhost:8081/"))
    socket = client._transport_for_url(httpx2.URL("https://llm.test/v1"))

    assert isinstance(proxied, httpx2.AsyncHTTPTransport)
    assert isinstance(proxied._pool, httpcore2.AsyncHTTPProxy)
    assert direct is client._transport
    assert isinstance(socket, httpx2.AsyncHTTPTransport)
    assert socket is not direct
    assert not isinstance(socket._pool, httpcore2.AsyncHTTPProxy)


@pytest.fixture()
def llm_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(model_settings, "llm", catalog())


@pytest.mark.usefixtures("llm_catalog")
def test_requests_name_catalog_models_only() -> None:
    """A request picks a chat model by id, and the endpoint stays the operator's."""
    chat = chat_llm(Preferences(model="big").model)
    assert chat is not None
    assert (chat.model, chat.provider.base_url) == ("big-27b", "http://llmhop/v1")

    # The aux role falls back to the default, capped by both limits.
    aux = aux_llm()
    assert aux is not None
    assert aux.max_tokens == min(4096, model_settings.llm.aux_max_tokens or 4096)

    for unknown in ("whisper", "elsewhere"):
        with pytest.raises(ValidationError):
            Preferences(model=unknown)

    with pytest.raises(ValidationError):
        ChatRequest.model_validate(
            {"id": "c", "messages": [], "llm": {"base_url": "https://evil.example"}}
        )


def test_catalog_references_are_checked() -> None:
    """A model naming a missing provider stops the boot."""
    with pytest.raises(ValidationError, match="unknown provider"):
        LlmSettings(models={"m": LlmModelSettings(provider="nowhere", model="m")})


@pytest.mark.parametrize(
    ("accept_terms", "auth", "error"),
    [
        (False, {}, "HIVEGENT_ACCEPT_TERMS"),
        (True, {"issuer": None}, "hivegent dev"),
        (True, {"audience": None}, "AUDIENCE"),
    ],
    ids=["terms", "issuer", "audience"],
)
def test_the_server_refuses_to_start_unguarded(
    configure: Configure, accept_terms: bool, auth: dict[str, object], error: str
) -> None:
    """Terms accepted, an issuer, and the audiences its tokens must name."""
    from hivegent.server.app import create_app

    configure(
        accept_terms=accept_terms, auth={"issuer": ISSUER, "audience": ["api"]} | auth
    )

    with pytest.raises(ValueError, match=error):
        create_app()


def test_only_dev_has_the_development_user_and_refuses_an_issuer(
    configure: Configure,
) -> None:
    from hivegent.auth import get_current_principal
    from hivegent.server.app import create_dev_app

    configure(accept_terms=True, auth={"issuer": None})

    assert get_current_principal in create_dev_app().dependency_overrides

    configure(accept_terms=True, auth={"issuer": ISSUER})

    with pytest.raises(ValueError, match="hivegent serve"):
        create_dev_app()


@pytest.mark.parametrize(
    ("host", "origin", "status"),
    [
        ("localhost:8000", "http://localhost:5173", 404),
        ("rebound.example:8000", "http://rebound.example:8000", 403),
        ("127.0.0.1:8000", "https://evil.example", 403),
    ],
    ids=["loopback", "rebound name", "cross-site"],
)
def test_the_development_server_answers_loopback_alone(
    configure: Configure, host: str, origin: str, status: int
) -> None:
    """Every caller of ``hivegent dev`` acts as its user, so neither a rebound name nor another site reaches it."""
    from hivegent.server.app import create_dev_app

    configure(accept_terms=True, auth={"issuer": None})
    client = TestClient(create_dev_app())

    assert (
        client.get("/missing", headers={"Host": host, "Origin": origin}).status_code
        == status
    )


def _configure_mcp(configure: Configure, **mcp: object) -> None:
    configure(
        auth={"issuer": ISSUER},
        mcp={
            "base_url": HttpUrl("https://hivegent.example.com/mcp"),
            "confirmation_key": SecretStr("k" * 32),
        }
        | mcp,
    )


def test_the_mcp_server_refuses_to_build_without_a_confirmation_key(
    configure: Configure,
) -> None:
    """Approvals are signed with an explicit key, never a random one."""
    from hivegent.mcp import build_mcp_app

    _configure_mcp(configure, confirmation_key=None)

    with pytest.raises(ValueError, match="confirmation_key"):
        build_mcp_app(dev=True)


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({"Host": "rebound.example"}, 421),
        ({"Host": "hivegent.example.com", "Origin": "https://evil.example"}, 403),
        ({"Host": "hivegent.example.com"}, 401),
    ],
    ids=["foreign host", "foreign origin", "no token"],
)
def test_the_mcp_endpoint_answers_its_own_host_and_origin_with_a_token_alone(
    configure: Configure, headers: dict[str, str], status: int
) -> None:
    """A rebound name or another site never reaches the tools, and a call without a token is refused."""
    from hivegent.mcp import build_mcp_app

    _configure_mcp(configure)
    client = TestClient(build_mcp_app().app)

    assert client.post("/mcp", headers=headers, json={}).status_code == status


@pytest.mark.usefixtures("llm_catalog")
def test_a_stale_preference_falls_back_to_its_default() -> None:
    """A stored choice outlives what it names, such as a model the catalog dropped, without failing a turn."""
    stored = Preferences.stored({"model": "gone", "mode": "read", "theme": "dark"})

    assert stored == Preferences(mode="read")


def test_responses_are_never_cached() -> None:
    """A response, a file one included, is kept out of every cache, since its URL names another account's data for the next caller."""
    app = FastAPI()
    app.add_middleware(NoStoreMiddleware)

    @app.get("/file")
    def file() -> PlainTextResponse:
        return PlainTextResponse("private", headers={"Last-Modified": "x"})

    assert TestClient(app).get("/file").headers["Cache-Control"] == "no-store"
