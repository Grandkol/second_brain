import asyncio
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import NamedTuple
from uuid import UUID, uuid4

import psycopg
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardMarkup, LinkPreviewOptions

from second_brain import material_policy
from second_brain.article_access import allowed, grant
from second_brain.article_content import Article, escape
from second_brain.article_documents import (
    Progress,
    Receipt,
    check_identity,
    confirmation,
    material_name,
    publish_results,
    restrict_prepared,
    with_comment,
)
from second_brain.article_http import BLOCKED, PRIVATE, Unavailable, fetch
from second_brain.article_images import MISSING, collect, publish_images
from second_brain.article_paths import IMAGES, source_folder
from second_brain.article_retry import changed, controls, preserve
from second_brain.bulk import assign, grouped, routine_success
from second_brain.delivery import (
    Capture,
    MessageKey,
    register_capture,
    register_receipt,
)
from second_brain.forwards import forward_controls, process_forward
from second_brain.link_collections import result as collection_result
from second_brain.material_card import can_publish, material_button, material_card
from second_brain.source_matches import find_match, link_plan, match_receipt
from second_brain.source_revisions import process_revision
from second_brain.sources import extract_source, request_url
from second_brain.task_versions import Connection
from second_brain.task_write import replace_document
from second_brain.tasks import InvalidTask, frontmatter
from second_brain.vault import (
    read_document,
    task_markdown,
)

ACCEPTED = "Ссылка принята"


def register_article(
    database: str,
    vault: Path,
    key: MessageKey,
    payload: Capture,
    url: str,
    now: datetime,
) -> tuple[UUID, str | Receipt | None] | UUID | None:
    with psycopg.connect(database) as db:
        repeat = register_capture(db, key, payload, now)
        if not repeat:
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
            assert isinstance(identifier, UUID)
            if assign(db, identifier, now):
                return identifier
        row = db.execute(
            """SELECT note_id,receipt,private FROM article_jobs JOIN telegram_captures USING(note_id)
                 WHERE bot_id=%s AND chat_id=%s AND message_id=%s""",
            key,
        ).fetchone()
        if not row:
            return None
        identifier, receipt, private = row
        assert isinstance(identifier, UUID)
        if grouped(db, identifier) or (repeat and not receipt):
            return identifier
        if match := match_receipt(db, vault, identifier):
            return identifier, match
        if (
            receipt
            and not private
            and not allowed(db, vault, identifier, bookmark=True)
        ):
            receipt = "🔒 Условия доступа изменились. Проверьте материал в хранилище."
        return identifier, receipt


def acknowledge(database: str, identifier: UUID, card: int) -> None:
    with psycopg.connect(database) as db:
        if db.execute(
            "UPDATE article_jobs SET accepted=true WHERE note_id=%s AND NOT accepted",
            (identifier,),
        ).rowcount:
            db.execute(
                "UPDATE telegram_captures SET progress_id=%s WHERE note_id=%s",
                (card, identifier),
            )


async def accept(
    bot: Bot,
    owner_id: int,
    database: str,
    identifier: UUID,
    receipt: str | Receipt | None,
    *,
    forward: Receipt | None = None,
) -> None:
    if isinstance(receipt, Receipt):
        await receipt.send(bot, owner_id, database)
        return
    markup = forward.markup if forward else None
    if not receipt:
        markup = markup or InlineKeyboardMarkup(inline_keyboard=[])
        markup.inline_keyboard.append(
            [material_button("Отменить", "abort", identifier)]
        )
    try:
        sent = await bot.send_message(
            owner_id,
            receipt or (forward.text if forward else ACCEPTED),
            reply_markup=markup,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    except (OSError, TelegramAPIError):
        await asyncio.to_thread(acknowledge, database, identifier, 0)
        return
    await asyncio.to_thread(acknowledge, database, identifier, sent.message_id)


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
    collection_id: UUID | None = None
    match_state: str | None = None


def pending_acceptance(database: str, bot_id: int, owner_id: int) -> list[UUID]:
    with psycopg.connect(database) as db:
        db.execute(
            """UPDATE source_revisions r SET state=CASE WHEN state='fetching' THEN 'interrupted' ELSE 'resume' END
        FROM telegram_captures c WHERE r.note_id=c.note_id AND c.bot_id=%s AND c.chat_id=%s
        AND state IN ('publishing','fetching')""",
            (bot_id, owner_id),
        )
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
    with db.transaction(), db.cursor(row_factory=psycopg.rows.class_row(Job)) as cursor:
        job = cursor.execute(
            """SELECT note_id AS identifier,url,created,started,path,content,receipt,previous,scope,grant_token,verified,
            COALESCE(article_plan->>'source_kind','article') AS source_kind,collection_id,
            (SELECT state FROM source_matches m WHERE m.note_id=article_jobs.note_id) AS match_state
            FROM article_jobs JOIN telegram_captures USING(note_id)
            WHERE bot_id=%s AND chat_id=%s AND accepted AND NOT notified
            AND (collect_until IS NULL OR collect_until <= %s)
            AND (notify_after IS NULL OR notify_after <= %s) ORDER BY message_id LIMIT 1
            FOR UPDATE OF article_jobs""",
            (bot_id, owner_id, now, now),
        ).fetchone()
        if job and job.scope == "forward":
            # Freeze membership before starting any downloads.
            db.execute(
                "UPDATE article_jobs SET collect_until=NULL WHERE note_id=%s AND collect_until IS NOT NULL",
                (job.identifier,),
            )
        return job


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
            return await process_revision(db, bot, owner_id, vault, database, clock())
        receipt = job.receipt
        if not receipt and job.match_state == "linking":
            receipt = await asyncio.to_thread(
                link_plan, db, vault, job.identifier, clock()
            )
        if not receipt:
            receipt = await asyncio.to_thread(find_match, db, vault, job.identifier)
        if not receipt and job.scope == "forward":
            receipt = await process_forward(bot, db, vault, job.identifier, clock())
            if not receipt:
                return True
        if not receipt:
            if not job.content:
                redirects: list[str] = []
                article, reason = await download(db, vault, job, redirects=redirects)
                if not await asyncio.to_thread(can_publish, db, job.identifier):
                    return True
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
        grouped_job = await asyncio.to_thread(grouped, db, job.identifier)
        if (
            not grouped_job
            and job.collection_id
            and not job.previous
            and job.match_state not in ("copy", "linking", "matched")
        ):
            result = await asyncio.to_thread(
                collection_result, db, vault, job.collection_id, job.identifier, clock()
            )
        elif match := await asyncio.to_thread(match_receipt, db, vault, job.identifier):
            result = (
                await asyncio.to_thread(
                    confirmation,
                    db,
                    vault,
                    job.identifier,
                    match.text,
                    clock(),
                    match.markup,
                )
                if job.match_state == "linking"
                else match
            )
        else:
            markup = await asyncio.to_thread(
                forward_controls if job.scope == "forward" else controls,
                db,
                job.identifier,
            )
            result = (
                Receipt(receipt, markup)
                if job.previous
                else await asyncio.to_thread(
                    confirmation, db, vault, job.identifier, receipt, clock(), markup
                )
            )
            if not await asyncio.to_thread(visible_receipt, db, vault, job.identifier):
                result = Receipt(
                    "🔒 Условия доступа изменились. Проверьте материал в хранилище."
                )
        try:
            if result:
                if (
                    grouped_job
                    and not job.previous
                    and await asyncio.to_thread(routine_success, db, job.identifier)
                ):
                    result = result._replace(text="")
                elif not job.previous and not job.collection_id and not grouped_job:
                    result = await asyncio.to_thread(
                        material_card, db, job.identifier, result
                    )
                message = await result.send(bot, owner_id, database)
                if (
                    message
                    and result.markup
                    and not grouped_job
                    and not job.collection_id
                ):
                    await asyncio.to_thread(
                        register_receipt,
                        db,
                        job.identifier,
                        (
                            message,
                            result.text,
                            result.markup.model_dump_json(exclude_none=True),
                        ),
                    )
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
            "UPDATE article_jobs SET notified=true,notify_after=NULL,notify_error=NULL WHERE note_id=%s AND receipt IS NOT NULL",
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


def visible_receipt(db: Connection, vault: Path, identifier: UUID) -> bool:
    row = db.execute(
        """SELECT path,partial,private FROM article_jobs JOIN telegram_captures USING(note_id)
        WHERE note_id=%s""",
        (identifier,),
    ).fetchone()
    if not row:
        return False
    path, partial, private = row
    return bool(
        private or allowed(db, vault, identifier, bookmark=bool(path and not partial))
    )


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
        if not db.execute(
            "SELECT 1 FROM article_jobs WHERE note_id=%s AND NOT notified",
            (job.identifier,),
        ).fetchone():
            return False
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
    return await retrieve(
        job.url,
        job.source_kind,
        job.scope,
        job.identifier,
        permitted,
        redirects,
        not job.previous,
    )


async def retrieve(
    url: str,
    kind: str,
    scope: str,
    identifier: UUID,
    permitted: Callable[[], bool],
    redirects: list[str] | None = None,
    keep_partial: bool = False,
) -> tuple[Article | None, str]:
    try:
        article = None
        async with asyncio.timeout(30):
            page = await fetch(request_url(url, kind), permitted, redirects=redirects)
            article = await asyncio.to_thread(extract_source, page, kind, url)
            if material_policy.text_only(scope):
                for image in list(article.root.iter("img")):
                    image.drop_tree()
            else:
                await collect(article, identifier, permitted)
            return article, ""
    except TimeoutError:
        if article:
            article.fields["reason"] = MISSING
            return article, ""
        return None, "Время ожидания сайта истекло."
    except Unavailable as error:
        if article and str(error) == PRIVATE and keep_partial:
            article.fields["reason"] = (
                "Изменились условия доступа. Загрузка изображений остановлена. "
                "Оставьте полученную копию или отправьте /save_private, затем ссылку "
                "и выберите объём загрузки. Новое сообщение создаст отдельный материал."
            )
            return article, PRIVATE
        return None, str(error)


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
        fields["completeness"] = (
            "Текст"
            if material_policy.text_only(job.scope)
            else "Текст и доступные изображения"
        )
        fields.update(article.fields)
        fields.update(article.fingerprints())
        fields["source_files"] = {
            str(IMAGES / job.identifier.hex / Path(name).name): sha256(data).hexdigest()
            for name, data in article.images.values()
        }
        fields.update(
            type="article",
            version=1,
        )
        title = article.fields.get("title", "")
        body = (f"# {escape(title)}\n\n" if title else "") + article.body
        if material_policy.SOURCE_SUMMARIES:
            fields["summary_link"] = f"[[05 Конспекты/{job.identifier}-v1]]"
            body += f"\n\n!{fields['summary_link']}"
    else:
        body = reason
        fields["reason"] = reason
    source_length = len(body)
    if job.previous:
        body = preserve(job.previous, fields, body)
    else:
        body = with_comment(db, job.identifier, body)
    if article and not material_policy.SOURCE_SUMMARIES and len(body) > source_length:
        # A later refresh must replace only the captured page, never the owner’s text.
        fields["source_length"] = source_length
    content = task_markdown(fields, body)
    folder = source_folder(job.source_kind)
    path = job.path or str(
        folder
        / material_name(
            vault,
            job.identifier,
            "" if private else title,
            "Статья" if article else "Закладка",
            folder,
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


def publish(db: Connection, vault: Path, job: Job, now: datetime) -> str:
    assert job.content and job.path
    raw = job.content.encode()
    fields, body = frontmatter(raw)
    path = Path(job.path)
    progress = Progress(db, vault, job.identifier, job.verified)
    marker = str(IMAGES / job.identifier.hex / ".private")
    choice = None
    try:
        if not job.previous and (match := find_match(db, vault, job.identifier)):
            return match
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
            if not job.previous:
                progress.record(path, raw)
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
                "UPDATE article_jobs SET receipt=%s,choice=%s,previous=NULL,verified='{}',warning=%s,bookmark=%s WHERE note_id=%s",
                (
                    receipt,
                    choice,
                    "reason" in fields and job.scope != "bookmark",
                    fields["type"] == "bookmark",
                    job.identifier,
                ),
            )
            if material_policy.SOURCE_SUMMARIES:
                from second_brain.summaries import enqueue_after_save

                receipt = enqueue_after_save(db, vault, job.identifier, receipt)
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
