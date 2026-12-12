"""FastMCP application assembly for Hivegent."""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from http import HTTPStatus
from typing import override
from urllib.parse import urlsplit

from exar.mcp import server
from exar.policy import allow_all
from fastapi import HTTPException
from fastmcp.server.auth import (
    AccessToken,
    AuthProvider,
    RemoteAuthProvider,
    TokenVerifier,
)
from fastmcp.server.http import StarletteWithLifespan
from pydantic import AnyHttpUrl
from starlette.middleware import Middleware
from starlette.routing import BaseRoute, Route

from ..auth import authenticate, dev_user
from ..config import settings
from ..config.common import MCP_PATH
from ..db.confirmations import PostgresNonces
from ..prompts import WORKSPACE_PATH_INSTRUCTIONS
from ..shared.l10n import DEFAULT_LANGUAGE
from ..store import User
from .adapter import ToolConfirmations, agent_tools, token_user

__all__ = ["HivegentVerifier", "McpApp", "build_mcp_app"]


class HivegentVerifier(TokenVerifier):
    """Verifies the issuer's tokens for *audience* with :func:`~hivegent.auth.authenticate`.

    The verification the REST API runs, so ``/mcp`` accepts the same tokens
    but for their audience, and logs why it refused one.
    A failure other than a refusal, such as an unreachable issuer, propagates
    rather than reads as an invalid token.
    """

    def __init__(self, audience: Collection[str]) -> None:
        super().__init__()
        self.audience = audience

    @override
    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            credential = await authenticate(token, self.audience)
        except HTTPException as error:
            if error.status_code == HTTPStatus.UNAUTHORIZED:
                return None

            raise

        claims = credential.claims
        scope = claims.get("scope")

        return AccessToken(
            token=token,
            client_id=credential.client,
            scopes=scope.split() if isinstance(scope, str) else [],
            expires_at=None
            if (end := credential.user.expires_at) is None
            else int(end),
            subject=credential.user.id,
            claims=dict(claims),
        )


def _auth(resource: str, origin: str) -> AuthProvider:
    """The issuer's authentication for the endpoint *resource* at *origin*."""
    issuer = settings.auth.issuer

    if issuer is None:
        raise ValueError("/mcp needs auth.issuer")

    # Clients register themselves with the issuer (RFC 7591), each with an id
    # of its own, so the token names this resource (RFC 8707), or the
    # configured client id.
    client_id = settings.mcp.client_id

    return RemoteAuthProvider(
        token_verifier=HivegentVerifier(
            [resource] if client_id is None else [resource, client_id]
        ),
        authorization_servers=[AnyHttpUrl(issuer)],
        base_url=resource,
        resource_base_url=origin,
    )


async def _dev_user(_token: AccessToken | None) -> User:
    return await dev_user()


@dataclass(frozen=True, slots=True)
class McpApp:
    """The ASGI app of the MCP server, whose lifespan the host runs, and the routes serving it at the host's root."""

    app: StarletteWithLifespan
    routes: Sequence[BaseRoute]


def build_mcp_app(
    *, dev: bool = False, middleware: Sequence[Middleware] = ()
) -> McpApp:
    """The MCP server, called by the issuer's tokens, or as the development user under *dev*.

    The endpoint is served at :data:`MCP_PATH` and the discovery document
    of its authentication where RFC 9728 places it, at the root.
    *middleware* wraps the endpoint.

    The path grammar every document argument speaks is stated once here, the
    way ``WORKSPACE_PATH_INSTRUCTIONS`` states it once for an agent run, rather
    than repeated in the description of every argument that names a path.
    An MCP client has no interface language, so it is served the default one.
    It keeps no sessions, each request getting a transport of its own, since a
    confirmation travels with the retried call and nothing else asks the client.
    It answers only requests naming its public host, or loopback, and from its
    public origin, a loopback one, or none, which a browser rebinding a name
    or posting from another site cannot forge.
    """
    base_url = settings.mcp.base_url

    if base_url is None:
        raise ValueError("/mcp needs mcp.base_url")

    # The resource is the origin joined with the endpoint's path, exactly
    # `base_url`, rather than the trailing-slash URL of a mount at `/mcp`.
    # Its settings hold its path to `MCP_PATH`, so stripping it leaves the origin.
    resource = str(base_url)
    origin = resource.removesuffix(MCP_PATH)
    auth = None if dev else _auth(resource, origin)
    key = settings.mcp.confirmation_key

    if key is None:
        raise ValueError("/mcp needs mcp.confirmation_key")

    confirmations = ToolConfirmations(
        key=key.get_secret_value().encode(), nonces=PostgresNonces()
    )

    mcp = server(
        agent_tools(_dev_user if dev else token_user, confirmations),
        # The served calls apply the host policy and ask through *confirmations* themselves.
        policy=allow_all,
        max_chars=settings.mcp.output_max_chars,
        # The data is our frontend's, and clients that get it hand it to their model in place of the text.
        structured=False,
        name="Hivegent",
        auth=auth,
        instructions=WORKSPACE_PATH_INSTRUCTIONS[DEFAULT_LANGUAGE].strip(),
    )
    app = mcp.http_app(
        path=MCP_PATH,
        middleware=list(middleware),
        stateless_http=True,
        host_origin_protection=True,
        allowed_hosts=[urlsplit(origin).netloc],
        allowed_origins=[origin],
    )
    discovery = [] if auth is None else auth.get_well_known_routes(MCP_PATH)

    return McpApp(app, [*discovery, Route(MCP_PATH, app)])
