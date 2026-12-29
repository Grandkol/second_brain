"""One anonymous, policy-checked HTTP resource, with no automatic retries."""

import asyncio
import re
import socket
import zlib
from collections.abc import Callable
from ipaddress import IPv6Address, ip_address
from typing import NamedTuple
from urllib.parse import unquote, urljoin, urlsplit

import aiohttp


class Unavailable(Exception):
    """Only fixed, owner-facing reasons may cross this boundary."""


BLOCKED = "Обращение к этому адресу запрещено."
PRIVATE = "🔒 Приватная ссылка. Загрузка не разрешена."
FAILED = "Сайт недоступен или соединение прервано."
MAX_HTML = 5 * 1024**2


class Resource(NamedTuple):
    url: str
    data: bytes
    mime: str
    charset: str | None


def public_socket(info: aiohttp.AddrInfoType) -> socket.socket:
    # Validate exactly the numeric address handed to connect(), including literals.
    family, kind, protocol, _, address = info
    check_address(address[0])
    return socket.socket(family, kind, protocol)


def check_address(host: str) -> None:
    ip = ip_address(host)
    if (
        not ip.is_global
        or ip.is_multicast
        or ip.is_reserved
        or str(ip) == "168.63.129.16"
        or isinstance(ip, IPv6Address)
        and (
            ip.ipv4_mapped
            or ip.sixtofour
            or ip.teredo
            or ip.scope_id
            or ip.is_site_local
        )
    ):
        raise Unavailable(BLOCKED)


def check_url(url: str) -> None:
    parts = urlsplit(url)
    host = (parts.hostname or "").rstrip(".")
    if (
        parts.scheme not in {"https", "http"}
        or not host
        or "@" in parts.netloc
        or "\\" in url
        or "%" in host
        or host.endswith((".localhost", ".local", ".internal", ".home.arpa"))
        or "." not in host
        and ":" not in host
        or parts.port == 0
    ):
        raise Unavailable(BLOCKED)


class ImageBudget:
    remaining = 32 * 1024**2


async def read_body(
    response: aiohttp.ClientResponse, budget: ImageBudget | None
) -> bytes:
    limit = min(8 * 1024**2, budget.remaining) if budget else MAX_HTML
    encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
    if encoding not in {"identity", "gzip", "deflate"}:
        raise Unavailable("Сайт использует неподдерживаемое сжатие.")
    decoder = None if encoding == "identity" else zlib.decompressobj(47)
    body = bytearray()
    async for chunk in response.content.iter_chunked(65536):
        block = decoder.decompress(chunk, limit - len(body) + 1) if decoder else chunk
        if budget:
            budget.remaining -= len(block)
        body.extend(block)
        if len(body) > limit:
            raise Unavailable("Превышен размер файла.")
        if decoder and decoder.unused_data:
            raise Unavailable("Некорректное сжатие.")
    if decoder and not decoder.eof:
        raise Unavailable(FAILED)
    return bytes(body)


async def fetch(
    url: str,
    allowed: Callable[[], bool],
    budget: ImageBudget | None = None,
    *,
    redirects: list[str] | None = None,
) -> Resource:
    attempts = 0

    async def once(
        request: aiohttp.ClientRequest, handler: aiohttp.ClientHandlerType
    ) -> aiohttp.ClientResponse:
        nonlocal attempts
        if attempts:
            raise Unavailable(FAILED)
        attempts += 1
        return await handler(request)

    try:
        async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(
                socket_factory=public_socket, use_dns_cache=False, force_close=True
            ),
            cookie_jar=aiohttp.DummyCookieJar(),
            auto_decompress=False,
            trust_env=False,
            headers={"Accept-Encoding": "gzip, deflate"},
            middlewares=(once,),
        ) as client:
            for hop in range(6):
                if not await asyncio.to_thread(allowed):
                    raise Unavailable(PRIVATE)
                check_url(url)
                if redirects is not None:
                    redirects.append(url)
                if re.search(
                    r"\.(pdf|mp4|mp3|webm|m4a|vtt|srt)(?:$|[;/])",
                    unquote(urlsplit(url).path),
                    re.IGNORECASE,
                ):
                    raise Unavailable("PDF, видео, аудио и субтитры не загружаются.")
                attempts = 0
                async with client.get(url, allow_redirects=False) as response:
                    if response.status in (
                        301,
                        302,
                        303,
                        307,
                        308,
                    ) and response.headers.get("Location"):
                        url = urljoin(url, response.headers["Location"])
                        continue
                    if response.status in (401, 403):
                        raise Unavailable("Сайт ограничил доступ или требует входа.")
                    if response.status != 200:
                        raise Unavailable("Сайт отказал в выдаче страницы.")
                    if not budget and response.content_type not in {
                        "text/html",
                        "application/xhtml+xml",
                    }:
                        raise Unavailable("Сайт вернул документ другого формата.")
                    return Resource(
                        url,
                        await read_body(response, budget),
                        response.content_type,
                        response.charset,
                    )
        raise Unavailable("Слишком много перенаправлений.")
    except (
        aiohttp.ClientError,
        OSError,
        ValueError,
        zlib.error,
        UnicodeError,
        OverflowError,
    ):
        raise Unavailable(FAILED) from None
