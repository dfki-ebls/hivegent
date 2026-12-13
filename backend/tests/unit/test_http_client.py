"""Tests for the direct client of operator endpoints."""

from collections.abc import AsyncIterator
from pathlib import Path

import anyio
import pytest
from anyio.abc import SocketStream

from hivegent.config.infra import NetworkSettings
from hivegent.http_client import get_trusted_http_client, shared_http_client_lifespan
from hivegent.security import OperatorUrl, UnsafeUrlError
from tests.conftest import Configure

ENDPOINT = OperatorUrl("http://xn--bcher-kva.test/v1")
URL = f"{ENDPOINT}/models"


@pytest.fixture()
async def socket_hits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configure: Configure
) -> AsyncIterator[list[bytes]]:
    """Serve HTTP on a unix socket mapped to a Unicode host and record each request."""
    hits: list[bytes] = []

    async def handle(client: SocketStream) -> None:
        async with client:
            request = b""

            while b"\r\n\r\n" not in request:
                request += await client.receive()

            hits.append(request)
            await client.send(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")

    # A relative path keeps clear of the unix socket path length limit.
    monkeypatch.chdir(tmp_path)
    configure(network=NetworkSettings(unix_sockets={"bücher.test": Path("s.sock")}))

    async with (
        await anyio.create_unix_listener("s.sock") as listener,
        anyio.create_task_group() as group,
    ):
        _ = group.start_soon(listener.serve, handle)
        yield hits
        group.cancel_scope.cancel()


async def test_trusted_client_reaches_its_socket_and_no_other_origin(
    socket_hits: list[bytes],
) -> None:
    """A configured socket host is served over its socket, keeping its Host header, and nothing else is reached."""
    async with shared_http_client_lifespan():
        client = get_trusted_http_client(ENDPOINT)

        with pytest.raises(UnsafeUrlError):
            _ = await client.get("http://bücher.test:8080/")

        assert socket_hits == []
        assert (await client.get(URL)).text == "ok"

    assert len(socket_hits) == 1
    assert b"Host: xn--bcher-kva.test" in socket_hits[0]
