import asyncio
import socket
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from unittest.mock import patch

from second_brain.articles import process_article
from tests.integration.scenario import DB, Scenario
from tests.test_capture import OWNER

site_address: ContextVar[tuple[str, int] | None] = ContextVar(
    "site_address", default=None
)


def response(body: str | bytes = "", *, status: int = 200, headers: str = "") -> bytes:
    data = body.encode() if isinstance(body, str) else body
    return (
        f"HTTP/1.1 {status} Synthetic\r\nContent-Type: text/html; charset=utf-8\r\n"
        f"Content-Length: {len(data)}\r\nConnection: close\r\n{headers}\r\n"
    ).encode() + data


@asynccontextmanager
async def site(
    reply: Callable[[str], bytes],
    ip: str = "1.1.1.1",
    gate: asyncio.Event | None = None,
) -> AsyncIterator[list[str]]:
    requests: list[str] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request = (await reader.readuntil(b"\r\n\r\n")).decode()
        requests.append(request)
        if gate:
            await gate.wait()
        writer.write(reply(request))
        writer.close()

    loop = asyncio.get_running_loop()
    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    connect = loop.sock_connect

    async def redirect(sock: socket.socket, addr: tuple[str, int]) -> None:
        assert addr == (ip, 80)
        local = server.sockets[0].getsockname()
        token = site_address.set(local)
        try:
            await connect(sock, local)
        finally:
            site_address.reset(token)

    async with server:
        with (
            patch.object(
                loop,
                "getaddrinfo",
                return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 80))],
            ),
            patch.object(loop, "sock_connect", side_effect=redirect),
        ):
            try:
                yield requests
            finally:
                if gate:
                    gate.set()


async def process(app: Scenario) -> bool:
    with patch.object(app.bot.session, "make_request", side_effect=app.exchange):
        return await process_article(app.bot, OWNER, app.vault, DB, lambda: app.now)


def download(
    app: Scenario, reply: Callable[[str], bytes], ip: str = "1.1.1.1"
) -> list[str]:
    async def run() -> list[str]:
        async with site(reply, ip) as requests:
            assert await process(app)
            return requests

    return asyncio.run(run())
