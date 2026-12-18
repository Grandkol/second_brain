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
