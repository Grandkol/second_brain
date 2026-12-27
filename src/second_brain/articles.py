import asyncio
import os
import re
import unicodedata
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path
from typing import NamedTuple
from uuid import UUID, uuid4

import psycopg
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import LinkPreviewOptions

from second_brain.article_access import allowed, grant
from second_brain.article_content import Article, escape
from second_brain.article_documents import (
    Progress,
    Receipt,
    check_identity,
    confirmation,
    publish_results,
    with_comment,
)
from second_brain.article_http import BLOCKED, PRIVATE, Unavailable, fetch
from second_brain.article_images import MISSING, collect, publish_images
from second_brain.article_paths import ARTICLES, IMAGES
from second_brain.article_retry import changed, controls, preserve
from second_brain.delivery import Capture, MessageKey, register_capture
from second_brain.sources import extract_source, request_url
from second_brain.task_versions import Connection
from second_brain.task_write import replace_document
from second_brain.tasks import InvalidTask, frontmatter
from second_brain.vault import (
    publication_directory,
    read_document,
    task_markdown,
)

ACCEPTED = "Ссылка принята"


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
    previous: str | None
    scope: str
    grant_token: UUID | None
    verified: list[str]
    source_kind: str = "article"


def pending_acceptance(database: str, bot_id: int, owner_id: int) -> list[UUID]:
    with psycopg.connect(database) as db:
        # Retry a local failure once per startup, keeping the prepared bytes.
        db.execute(
            """UPDATE article_jobs j SET partial=false,receipt=NULL,notified=false
            FROM telegram_captures c WHERE j.note_id=c.note_id AND c.bot_id=%s AND c.chat_id=%s
            AND j.partial""",
            (bot_id, owner_id),
        )
        return [
            row[0]
            for row in db.execute(
                """SELECT note_id FROM article_jobs JOIN telegram_captures USING(note_id)
                 WHERE bot_id=%s AND chat_id=%s AND NOT accepted ORDER BY message_id""",
                (bot_id, owner_id),
            )
        ]


def claim(db: Connection, bot_id: int, owner_id: int, now: datetime) -> Job | None:
    lock = db.execute(
        "SELECT pg_try_advisory_lock(hashtextextended(%s,0))",
        (f"articles:{bot_id}:{owner_id}",),
    ).fetchone()
    if not lock or not lock[0]:
        return None
    with db.cursor(row_factory=psycopg.rows.class_row(Job)) as cursor:
        return cursor.execute(
            """SELECT note_id AS identifier,url,created,started,path,content,receipt,previous,scope,grant_token,verified,
            COALESCE(article_plan->>'source_kind','article') AS source_kind
            FROM article_jobs JOIN telegram_captures USING(note_id)
            WHERE bot_id=%s AND chat_id=%s AND accepted AND NOT notified
            AND (notify_after IS NULL OR notify_after <= %s) ORDER BY message_id LIMIT 1""",
            (bot_id, owner_id, now),
        ).fetchone()


async def process_article(
    bot: Bot, owner_id: int, vault: Path, database: str, clock: Callable[[], datetime]
) -> bool:
    # A worker thread can finish opening the session after polling has stopped.
    opening = asyncio.create_task(
        asyncio.to_thread(lambda: psycopg.connect(database, autocommit=True))
    )
    try:
        db: Connection = await asyncio.shield(opening)
    except asyncio.CancelledError:
        # A concurrent connection error must not restart a cancelled worker.
        with suppress(psycopg.Error, OSError):
            db = await opening
            await asyncio.to_thread(db.close)
        raise
    try:
        job = await asyncio.to_thread(claim, db, bot.id, owner_id, clock())
        if not job:
            return False
        receipt = job.receipt
        if not receipt:
            if not job.content:
                redirects: list[str] = []
                article, reason = await download(db, vault, job, redirects=redirects)
                job = await asyncio.to_thread(
                    prepare,
                    db,
                    vault,
                    job,
                    clock(),
                    article,
                    reason,
                    redirects[-1] if redirects else job.url,
                )
            receipt = await asyncio.to_thread(publish, db, vault, job, clock())
        markup = await asyncio.to_thread(controls, db, job.identifier)
        result = (
            Receipt(receipt, markup)
            if job.previous
            else await asyncio.to_thread(
                confirmation, db, vault, job.identifier, receipt, clock(), markup
            )
        )
        try:
            await result.send(bot, owner_id, database)
        except (TelegramAPIError, OSError) as exc:
            await asyncio.to_thread(
                db.execute,
                """UPDATE article_jobs SET notify_after=%s, notify_failures=notify_failures+1,
                   notify_error=%s WHERE note_id=%s""",
                (
                    clock() + timedelta(minutes=1),
                    "telegram" if isinstance(exc, TelegramAPIError) else "transport",
                    job.identifier,
                ),
            )
            raise
        await asyncio.to_thread(
            db.execute,
            "UPDATE article_jobs SET notified=true,notify_after=NULL,notify_error=NULL WHERE note_id=%s",
            (job.identifier,),
        )
        return True
    finally:
        closing = asyncio.create_task(asyncio.to_thread(db.close))
        try:
            await asyncio.shield(closing)
        except asyncio.CancelledError:
            with suppress(psycopg.Error, OSError):
                await closing
            raise


def authorized(
    db: Connection, vault: Path, job: Job, *, own_marker: bool = False
) -> bool:
    if job.scope == "auto":
        if not job.previous:
            return allowed(db, vault, job.identifier)
        if not allowed(db, vault, job.identifier, bookmark=True):
            return False
    if not job.grant_token:
        return False
    if grant(db, vault, job.identifier, bookmark=bool(job.previous)) == job.grant_token:
        return True
    return bool(
        own_marker
        and grant(
            db, vault, job.identifier, own_marker=True, bookmark=bool(job.previous)
        )
        == job.grant_token
    )


async def download(
    db: Connection, vault: Path, job: Job, *, redirects: list[str] | None = None
) -> tuple[Article | None, str]:
    if job.scope == "bookmark":
        return None, "Вы выбрали сохранение ссылки без загрузки."

    def permitted() -> bool:
        if job.previous and job.path:
            try:
                path = Path(job.path)
                check_identity(vault, path, job.identifier)
                if read_document(vault, path) != job.previous.encode():
                    return False
            except OSError:
                return False
        return authorized(db, vault, job)

    if job.started:
        return None, "Предыдущая загрузка была прервана."
    await asyncio.to_thread(
        db.execute,
        "UPDATE article_jobs SET started=true WHERE note_id=%s",
        (job.identifier,),
    )
    try:
        article = None
        async with asyncio.timeout(30):
            page = await fetch(
                request_url(job.url, job.source_kind), permitted, redirects=redirects
            )
            article = await asyncio.to_thread(
                extract_source, page, job.source_kind, job.url
            )
            if job.scope != "text":
                await collect(article, job.identifier, permitted)
            return article, ""
    except TimeoutError:
        if article:
            article.fields["reason"] = MISSING
            return article, ""
        return None, "Время ожидания сайта истекло."
    except Unavailable as error:
        if article and str(error) == PRIVATE and not job.previous:
            article.fields["reason"] = (
                "Изменились условия доступа. Загрузка изображений остановлена. "
                "Оставьте полученную копию или отправьте /save_private, затем ссылку "
                "и выберите объём загрузки. Новое сообщение создаст отдельный материал."
            )
            return article, PRIVATE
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
    final_url: str | None = None,
) -> Job:
    private = (not job.previous and reason == PRIVATE) or not allowed(
        db, vault, job.identifier
    )
    fields: dict[str, object] = {
        "id": str(job.identifier),
        "url": job.url,
        "source_kind": job.source_kind,
        "final_url": final_url or job.url,
        "completeness": "Только ссылка",
        "type": "bookmark",
        "source": "telegram",
        "created": job.created.isoformat(),
        "saved_at": now.isoformat(),
        "private": private,
    }
    title = ""
    if article:
        summary = f"[[05 Конспекты/{job.identifier}-v1]]"
        fields["completeness"] = (
            "Текст" if job.scope == "text" else "Текст и доступные изображения"
        )
        fields.update(article.fields)
        fields.update(
            type="article",
            version=1,
            summary_link=summary,
        )
        title = article.fields.get("title", "")
        body = (f"# {escape(title)}\n\n" if title else "") + article.body
        body += f"\n\n!{summary}"
    else:
        body = reason
        fields["reason"] = reason
    if job.previous:
        body = preserve(job.previous, fields, body)
    else:
        body = with_comment(db, job.identifier, body)
    content = task_markdown(fields, body)
    path = job.path or str(
        ARTICLES
        / material_name(
            vault,
            job.identifier,
            "" if private else title,
            "Статья" if article else "Закладка",
        )
    )
    with db.transaction():
        if article:
            for path_name, data in article.images.values():
                db.execute(
                    "INSERT INTO article_images(note_id,path,data) VALUES (%s,%s,%b)",
                    (job.identifier, path_name, data),
                )
        db.execute(
            "UPDATE article_jobs SET path=%s, content=%s WHERE note_id=%s",
            (path, content, job.identifier),
        )
        db.execute(
            "UPDATE telegram_captures SET private=%s WHERE note_id=%s",
            (private, job.identifier),
        )
    return job._replace(content=content, path=path)


def restrict_prepared(
    progress: Progress, path: Path, fields: dict[str, object], body: str
) -> tuple[Path, bytes]:
    """Close a staged document only while it is still unpublished."""
    if str(path) in progress.verified:
        raise OSError("Access changed after publication")
    try:
        read_document(progress.vault, path)
    except FileNotFoundError:
        pass
    else:
        raise OSError("Cannot replace a published document")
    fields["private"] = True
    content = task_markdown(fields, body)
    label = "Статья" if fields["type"] == "article" else "Закладка"
    path = ARTICLES / material_name(progress.vault, progress.identifier, "", label)
    check_identity(progress.vault, path, progress.identifier)
    with progress.db.transaction():
        progress.db.execute(
            "UPDATE article_jobs SET path=%s, content=%s WHERE note_id=%s",
            (str(path), content, progress.identifier),
        )
        progress.db.execute(
            "UPDATE telegram_captures SET private=true WHERE note_id=%s",
            (progress.identifier,),
        )
    return path, content.encode()


def publish(db: Connection, vault: Path, job: Job, now: datetime) -> str:
    assert job.content and job.path
    raw = job.content.encode()
    fields, body = frontmatter(raw)
    path = Path(job.path)
    progress = Progress(db, vault, job.identifier, job.verified)
    marker = str(IMAGES / job.identifier.hex / ".private")
    choice = None
    try:
        check_identity(vault, path, job.identifier)
        if job.previous:
            current = read_document(vault, path)
            if current not in (raw, job.previous.encode()):
                return changed(db, vault, job.identifier, path, job.url)
            if current != raw and not authorized(
                db, vault, job, own_marker=marker in progress.verified
            ):
                return changed(db, vault, job.identifier, path, job.url, access=True)
        private = bool(fields["private"]) or (
            not job.previous and not allowed(db, vault, job.identifier)
        )
        publish_images(progress, private)
        if not job.previous and not fields["private"]:
            if not private and not allowed(db, vault, job.identifier):
                # Stop if a folder was closed during image publication.
                raise OSError("Access changed during publication")
            if private:
                path, raw = restrict_prepared(progress, path, fields, body)
        if job.previous:
            if read_document(vault, path) != raw:
                if not authorized(
                    db, vault, job, own_marker=marker in progress.verified
                ):
                    return changed(
                        db, vault, job.identifier, path, job.url, access=True
                    )
                try:
                    replace_document(vault, path, job.previous.encode(), raw)
                except OSError:
                    if read_document(vault, path) != job.previous.encode():
                        return changed(db, vault, job.identifier, path, job.url)
                    raise
            if read_document(vault, path) != raw:
                raise OSError("Unverified publication")
        else:
            progress.publish(path, raw)
        receipt = (
            f"Сохранена только ссылка\n{path.name}\n{fields['reason']}"
            if fields["type"] == "bookmark"
            else f"Статья сохранена на сервере\n{path.name}"
            + (f"\n{fields['reason']}" if "reason" in fields else "")
        )
        if fields["private"] and "🔒" not in receipt:
            receipt = "🔒 " + receipt
        progress.saved.insert(0, receipt)
        if not job.previous:
            publish_results(progress, path, raw)
        with db.transaction():
            progress.schedule(now)
            receipt = "\n".join(progress.saved)
            db.execute("DELETE FROM article_images WHERE note_id=%s", (job.identifier,))
            if fields["type"] == "bookmark" and fields["reason"] != BLOCKED:
                choice = uuid4()
                receipt += "\nУспешная загрузка дополнит эту закладку."
            db.execute(
                "UPDATE telegram_captures SET pending_text=NULL,answered=true WHERE note_id=%s",
                (job.identifier,),
            )
            db.execute(
                "UPDATE article_jobs SET receipt=%s,choice=%s,previous=NULL,verified='{}' WHERE note_id=%s",
                (receipt, choice, job.identifier),
            )
    except (OSError, InvalidTask):
        receipt = "\n".join(
            [
                "Не удалось завершить сохранение.",
                f"UUID материала — {job.identifier}",
                *progress.saved,
                f"{progress.pending} Проверьте доступ к хранилищу и версии файлов. После сверки перезапустите бота.",
            ]
        )
        db.execute(
            "UPDATE article_jobs SET receipt=%s,partial=true WHERE note_id=%s",
            (receipt, job.identifier),
        )
    return receipt
