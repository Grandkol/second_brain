import asyncio
import os
import warnings
from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from uuid import UUID

from PIL import Image

from second_brain.article_content import Article, image_url
from second_brain.article_http import PRIVATE, ImageBudget, Resource, Unavailable, fetch
from second_brain.task_versions import Connection
from second_brain.vault import publish_file

IMAGES = Path("08 Вложения/Изображения")
MISSING = "Некоторые изображения пропущены."
FORMATS = {
    "image/png": ("PNG", "png"),
    "image/jpeg": ("JPEG", "jpg"),
    "image/webp": ("WEBP", "webp"),
}


def extension(image: Resource) -> str | None:
    if image.mime not in FORMATS:
        return None
    kind, ext = FORMATS[image.mime]
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            with Image.open(BytesIO(image.data), formats=[kind]) as raster:
                raster.verify()
            with Image.open(BytesIO(image.data), formats=[kind]) as raster:
                raster.load()
    except (
        OSError,
        ValueError,
        SyntaxError,
        EOFError,
        Warning,
        Image.DecompressionBombError,
    ):
        return None
    return ext


async def collect(
    article: Article, identifier: UUID, allowed: Callable[[], bool]
) -> None:
    budget = ImageBudget()
    seen: set[str] = set()
    for node in article.root.iter("img"):
        if any(parent.tag in {"pre", "code"} for parent in node.iterancestors()):
            continue
        url = image_url(node, article.fields["final_url"])
        if url in seen:
            continue
        if url and len(seen) < 20 and budget.remaining > 0:
            seen.add(url)
            try:
                image = await fetch(url, allowed, budget)
                ext = await asyncio.to_thread(extension, image)
                if ext:
                    path = IMAGES / identifier.hex / f"{len(seen)}.{ext}"
                    article.images[url] = (
                        os.path.relpath(path, "02 Материалы/Статьи"),
                        image.data,
                    )
                    continue
            except Unavailable as error:
                if str(error) == PRIVATE:
                    raise
        article.fields["reason"] = MISSING


def publish_images(
    db: Connection, vault: Path, identifier: UUID, private: bool
) -> None:
    for path, data in db.execute(
        "SELECT path,data FROM article_images WHERE note_id=%s",
        (identifier,),
        binary=True,
    ):
        folder = IMAGES / identifier.hex
        if private:
            publish_file(vault, folder / ".private", b"")
        publish_file(vault, folder / Path(path).name, data)
