"""Contract for local sentence encoders."""

import os
from math import hypot, isfinite
from pathlib import Path
from typing import Protocol

from second_brain.local_model import local_model
from second_brain.task_versions import TaskSession


class Embeddings(Protocol):
    key: str
    threshold: float

    def encode(self, texts: list[str], *, query: bool) -> list[list[float]]: ...


def configured(session: TaskSession) -> Embeddings | None:
    if name := os.getenv("SEARCH_MODEL"):
        return local_model(Path(os.getenv("SEARCH_MODELS_DIR", "")), name)
    return None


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
    except Exception:
        # Never pass model diagnostics (possibly including input) to the bot.
        raise Unavailable from None
