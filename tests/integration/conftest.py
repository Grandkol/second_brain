from collections.abc import Iterator

import psycopg
import pytest

from tests.test_capture import DATABASE


@pytest.fixture
def database() -> Iterator[psycopg.Connection[tuple[object, ...]]]:
    with psycopg.connect(DATABASE, autocommit=True) as db:
        db.execute("CREATE DATABASE recovery")
        try:
            yield db
        finally:
            db.execute("DROP DATABASE recovery")


@pytest.fixture
def offline_ai(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Only allow the synthetic site's redirected socket. libpq uses its own socket."""
    import socket
    from typing import Never

    from tests.integration.article_site import site_address

    unexpected = False
    connect = socket.socket.connect

    def deny(*args: object, **kwargs: object) -> Never:
        nonlocal unexpected
        unexpected = True
        raise OSError("Network disabled")

    def local(sock: socket.socket, address: tuple[str, int]) -> None:
        if address is None or address != site_address.get():
            deny()
        connect(sock, address)

    monkeypatch.setattr(socket, "getaddrinfo", deny)
    monkeypatch.setattr(socket, "gethostbyname", deny)
    monkeypatch.setattr(socket.socket, "connect", local)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)
    monkeypatch.setattr(socket.socket, "sendto", deny)
    yield
    # Application code may have handled the transport failure.
    assert not unexpected, "Unexpected network access in AI scenario"
