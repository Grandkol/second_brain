import asyncio
import os
import re
import unicodedata
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import NamedTuple
from uuid import UUID

import psycopg
from aiogram import Bot
from aiogram.types import LinkPreviewOptions, Message
from ruamel.yaml.error import YAMLError

from second_brain.article_content import Article, escape, extract
from second_brain.article_http import PRIVATE, Unavailable, fetch
from second_brain.delivery import Capture, MessageKey, register_capture
from second_brain.privacy import open_folder, shareable
from second_brain.task_versions import Connection
from second_brain.tasks import frontmatter
from second_brain.vault import (
    WriteFailure,
    publication_directory,
    publish_file,
    read_document,
    task_markdown,
)

ARTICLES = Path("02 Материалы/Статьи")
IMAGES = Path("08 Вложения/Изображения")
ACCEPTED = "Ссылка принята"


def single_url(message: Message) -> str | None:
    text = message.text or ""
    if len(re.findall(r"https?://", text, re.IGNORECASE)) != 1:
        return None
    if any(entity.type == "text_link" for entity in message.entities or ()):
        return None
    raw = text.strip().rstrip(".,;:!?…")
    for left, right in ("()", "[]", "<>", "«»", '""'):
        if raw.startswith(left) and raw.endswith(right):
            raw = raw[1:-1].strip()
    if not re.fullmatch(r"https?://[^/\s?#]+[^\s<>]*", raw, re.IGNORECASE):
        return None
    for entity in message.entities or ():
        if entity.type == "url":
            extracted = entity.extract_from(text)
            if extracted.rstrip(".,;:!?…") != raw:
                return None
            if text.strip() == extracted:
                return extracted
    if raw.count("(") != raw.count(")"):
        return None
    return raw


def folders_open(vault: Path) -> bool:
    for folder in (ARTICLES, IMAGES):
        for parent in (folder, *folder.parents):
            try:
                if not open_folder(vault, parent):
                    return False
                break
            except FileNotFoundError:
                continue
        else:
            return False
    return True


def allowed(db: Connection, vault: Path, identifier: UUID) -> bool:
    row = db.execute(
        """SELECT bot_id,chat_id,reply_to FROM telegram_captures
                    WHERE note_id=%s AND NOT private""",
        (identifier,),
    ).fetchone()
    try:
        return bool(row and folders_open(vault) and shareable(db, vault, *row))
    except (OSError, WriteFailure):
        return False


def register_article(
    database: str, vault: Path, key: MessageKey, payload: Capture, url: str
) -> tuple[UUID, str | None] | None:
    with psycopg.connect(database) as db:
        if not register_capture(db, key, payload):
            (identifier,) = (
                db.execute(
                    "SELECT note_id FROM telegram_captures WHERE bot_id=%s AND chat_id=%s AND message_id=%s",
                    key,
                ).fetchone()
                or ()
            )
            if not allowed(db, vault, identifier):
                db.execute(
                    "UPDATE telegram_captures SET private=true WHERE note_id=%s",
                    (identifier,),
                )
            db.execute(
                "INSERT INTO article_jobs(note_id,url) VALUES (%s,%s)",
                (identifier, url),
            )
        return db.execute(
            """SELECT note_id,receipt FROM article_jobs JOIN telegram_captures USING(note_id)
                 WHERE bot_id=%s AND chat_id=%s AND message_id=%s""",
            key,
        ).fetchone()


def acknowledge(database: str, identifier: UUID) -> None:
    with psycopg.connect(database) as db:
        db.execute(
            "UPDATE article_jobs SET accepted=true WHERE note_id=%s AND NOT accepted",
            (identifier,),
        )


async def accept(
    bot: Bot, owner_id: int, database: str, identifier: UUID, receipt: str | None
) -> None:
    await bot.send_message(
        owner_id,
        receipt or ACCEPTED,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )
    await asyncio.to_thread(acknowledge, database, identifier)


class Job(NamedTuple):
    identifier: UUID
    url: str
    created: datetime
    started: bool
    path: str | None
    content: str | None
    receipt: str | None


def pending_acceptance(database: str, bot_id: int, owner_id: int) -> list[UUID]:
    with psycopg.connect(database) as db:
        return [
            row[0]
            for row in db.execute(
                """SELECT note_id FROM article_jobs JOIN telegram_captures USING(note_id)
                 WHERE bot_id=%s AND chat_id=%s AND NOT accepted ORDER BY message_id""",
                (bot_id, owner_id),
            )
        ]


def claim(db: Connection, bot_id: int, owner_id: int) -> Job | None:
    lock = db.execute(
        "SELECT pg_try_advisory_lock(hashtextextended(%s,0))",
        (f"articles:{bot_id}:{owner_id}",),
    ).fetchone()
    if not lock or not lock[0]:
        return None
    with db.cursor(row_factory=psycopg.rows.class_row(Job)) as cursor:
        return cursor.execute(
            """SELECT note_id AS identifier,url,created,started,path,content,receipt
            FROM article_jobs JOIN telegram_captures USING(note_id)
            WHERE bot_id=%s AND chat_id=%s AND accepted AND NOT notified ORDER BY message_id LIMIT 1""",
            (bot_id, owner_id),
        ).fetchone()


async def process_article(
    bot: Bot, owner_id: int, vault: Path, database: str, clock: Callable[[], datetime]
) -> bool:
    db: Connection = await asyncio.to_thread(
        lambda: psycopg.connect(database, autocommit=True)
    )
    try:
        job = await asyncio.to_thread(claim, db, bot.id, owner_id)
        if not job:
            return False
        receipt = job.receipt
        if not receipt:
            if not job.content:
                article, reason = await download(db, vault, job)
                job = await asyncio.to_thread(
                    prepare, db, vault, job, clock(), article, reason
                )
            receipt = await asyncio.to_thread(publish, db, vault, job)
        await bot.send_message(
            owner_id, receipt, link_preview_options=LinkPreviewOptions(is_disabled=True)
        )
        await asyncio.to_thread(
            db.execute,
            "UPDATE article_jobs SET notified=true WHERE note_id=%s",
            (job.identifier,),
        )
        return True
    finally:
        await asyncio.to_thread(db.close)


async def download(db: Connection, vault: Path, job: Job) -> tuple[Article | None, str]:
    if job.started:
        return None, "Предыдущая загрузка была прервана."
    await asyncio.to_thread(
        db.execute,
        "UPDATE article_jobs SET started=true WHERE note_id=%s",
        (job.identifier,),
    )
    try:
        async with asyncio.timeout(30):
            page = await fetch(job.url, lambda: allowed(db, vault, job.identifier))
            return await asyncio.to_thread(extract, page), ""
    except TimeoutError:
        return None, "Время ожидания сайта истекло."
    except Unavailable as error:
        return None, str(error)


def material_name(vault: Path, identifier: UUID, title: str, fallback: str) -> str:
    title = unicodedata.normalize("NFC", title)
    title = re.sub(r'[<>:"/\\|?*#^\[\]\x00-\x1f]', " ", title)
    title = " ".join(title.split())[:55].strip(" .")
    if not title or re.fullmatch(
        r"(?i)(con|aux|prn|nul|com[0-9¹²³]|lpt[0-9¹²³])", title.split(".")[0].strip()
    ):
        title = f"{fallback} {identifier.hex[:8]}"
    try:
        with publication_directory(vault, ARTICLES) as directory:
            taken = {
                unicodedata.normalize("NFC", entry).casefold()
                for entry in os.listdir(directory)
            }
    except OSError:
        taken = set()
    name = f"{title}.md"
    counter = 0
    while name.casefold() in taken:
        counter += 1
        suffix = identifier.hex[:8] + (f"-{counter}" if counter > 1 else "")
        name = f"{title} — {suffix}.md"
    return name


def prepare(
    db: Connection,
    vault: Path,
    job: Job,
    now: datetime,
    article: Article | None,
    reason: str,
) -> Job:
    private = reason == PRIVATE or not allowed(db, vault, job.identifier)
    fields: dict[str, object] = {
        "id": str(job.identifier),
        "url": job.url,
        "type": "bookmark",
        "source": "telegram",
        "created": job.created.isoformat(),
        "saved_at": now.isoformat(),
        "private": private,
    }
    title = ""
    if article:
        fields.update(article.fields)
        fields.update(
            type="article",
            version=1,
            summary_link=f"[[05 Конспекты/{job.identifier}-v1]]",
        )
        title = article.fields.get("title", "")
        body = (f"# {escape(title)}\n\n" if title else "") + article.body
    else:
        body = reason
        fields["reason"] = reason
    content = task_markdown(fields, body)
    path = str(
        ARTICLES
        / material_name(
            vault,
            job.identifier,
            "" if private else title,
            "Статья" if article else "Закладка",
        )
    )
    with db.transaction():
        db.execute(
            "UPDATE article_jobs SET path=%s, content=%s WHERE note_id=%s",
            (path, content, job.identifier),
        )
        db.execute(
            "UPDATE telegram_captures SET private=%s WHERE note_id=%s",
            (private, job.identifier),
        )
    return job._replace(content=content, path=path)


def check_identity(vault: Path, expected: Path, identifier: UUID) -> None:
    def fail(error: OSError) -> None:
        raise error

    for folder, _, names in vault.walk(on_error=fail):
        for name in names:
            relative = (folder / name).relative_to(vault)
            if relative == expected or relative.suffix.lower() != ".md":
                continue
            raw = read_document(vault, relative)
            if identifier.hex.encode() not in raw.lower().replace(b"-", b""):
                continue
            try:
                fields, _ = frontmatter(raw)
                if "id" in fields and UUID(str(fields["id"])) == identifier:
                    raise OSError("Document moved or duplicated")
            except (ValueError, TypeError, YAMLError, OverflowError, RecursionError):
                raise OSError("Ambiguous document") from None


def publish(db: Connection, vault: Path, job: Job) -> str:
    assert job.content and job.path
    raw = job.content.encode()
    fields, _ = frontmatter(raw)
    path = Path(job.path)
    try:
        check_identity(vault, path, job.identifier)
        publish_file(vault, path, raw)
        receipt = (
            f"Сохранена только ссылка\n{path.name}\n{fields['reason']}"
            if fields["type"] == "bookmark"
            else f"Статья сохранена на сервере\n{path.name}"
        )
    except OSError:
        receipt = "Не удалось завершить сохранение. Проверьте доступ к хранилищу и запись материала."
    else:
        db.execute(
            "UPDATE telegram_captures SET pending_text=NULL,answered=true WHERE note_id=%s",
            (job.identifier,),
        )
    db.execute(
        "UPDATE article_jobs SET receipt=%s WHERE note_id=%s", (receipt, job.identifier)
    )
    return receipt
