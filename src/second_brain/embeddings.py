"""Contract for local sentence encoders."""

import os
from math import hypot, isfinite
from pathlib import Path
from typing import Protocol

import psycopg

from second_brain.local_model import PROFILES, local_model
from second_brain.task_versions import TaskSession


class Embeddings(Protocol):
    key: str
    threshold: float
    heading_threshold: float

    def encode(self, texts: list[str], *, query: bool) -> list[list[float]]: ...


def profile(name: str) -> Embeddings:
    return local_model(Path(os.getenv("SEARCH_MODELS_DIR", "")), name)


def resolve(key: str) -> Embeddings:
    for name in PROFILES:
        model = profile(name)
        if model.key == key:
            return model
    raise Unavailable


def configured(session: TaskSession) -> Embeddings | None:
    name = os.getenv("SEARCH_MODEL")
    if not name:
        return None
    with psycopg.connect(session.database, autocommit=True) as db:
        row = db.execute(
            "SELECT active FROM search_models WHERE bot_id=%s AND owner_id=%s",
            (session.bot_id, session.owner_id),
        ).fetchone()
        if not row:
            if name not in PROFILES:
                raise Unavailable
            row = db.execute(
                """INSERT INTO search_models (bot_id,owner_id,active) VALUES (%s,%s,%s)
                   ON CONFLICT(bot_id,owner_id) DO UPDATE SET active=search_models.active
                   RETURNING active""",
                (session.bot_id, session.owner_id, profile(name).key),
            ).fetchone()
            assert row
    return resolve(row[0])


class Unavailable(Exception):
    """An encoder failed or returned invalid data."""


def vectors(model: Embeddings, texts: list[str], *, query: bool) -> list[list[float]]:
    try:
        encoded = model.encode(texts, query=query)
        if len(encoded) != len(texts):
            raise Unavailable
        result = []
        for vector in encoded:
            length = hypot(*vector)
            if len(vector) != 384 or not isfinite(length) or not length:
                raise Unavailable
            result.append([value / length for value in vector])
        return result
    except Exception:  # noqa: BLE001 - decoder failures may include source text
        raise Unavailable from None
