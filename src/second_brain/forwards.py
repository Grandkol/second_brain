"""Capture forwarded Telegram posts as local sources through the article queue."""

import asyncio
import re
from datetime import datetime
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message
from psycopg.types.json import Jsonb
from ruamel.yaml.error import YAMLError

from second_brain.article_access import allowed
from second_brain.article_content import escape
from second_brain.article_documents import (
    Progress,
    check_identity,
    material_name,
    restrict_prepared,
)
from second_brain.article_paths import TELEGRAM
from second_brain.delivery import Capture, MessageKey, register_capture
from second_brain.forward_content import forwarded_post
from second_brain.forward_files import UNAVAILABLE, attachment, publish_files, receive
from second_brain.material_actions import action_button
from second_brain.notes import button
from second_brain.privacy import privacy_mode
from second_brain.task_versions import Connection, TaskSession
from second_brain.task_write import replace_document
from second_brain.tasks import frontmatter
from second_brain.vault import read_document, task_markdown


def register_forward(session: TaskSession, message: Message, zone: str) -> str:
    post = forwarded_post(message)
    key = MessageKey(session.bot_id, session.owner_id, message.message_id)
    reply = (
        message.reply_to_message.message_id
        if message.reply_to_message
        else -1
        if message.external_reply
        else None
    )
    with psycopg.connect(session.database) as db:
        repeat = register_capture(
            db, key, Capture(message.date, post["text"], "note", zone, reply_to=reply)
        )
        row = db.execute(
            "SELECT note_id,receipt,path,partial FROM telegram_captures LEFT JOIN article_jobs USING(note_id) WHERE bot_id=%s AND chat_id=%s AND message_id=%s",
            key,
        ).fetchone()
        assert row
        identifier, receipt, path, partial = row
        if not repeat:
            db.execute(
                "INSERT INTO article_jobs(note_id,url,scope,accepted) VALUES(%s,%s,'forward',true)",
                (identifier, post["url"]),
            )
            db.execute(
                "INSERT INTO forward_parts(note_id,message_id,post,attachment) VALUES(%s,%s,%s,%s)",
                (
                    identifier,
                    key.message_id,
                    Jsonb(post),
                    Jsonb(media) if (media := attachment(message)) else None,
                ),
            )
        private = not allowed(db, session.vault, identifier, bookmark=bool(receipt))
        if private and not repeat:
            db.execute(
                "UPDATE telegram_captures SET private=true WHERE note_id=%s",
                (identifier,),
            )
        if private:
            if receipt and path and not partial:
                return "🔒 Приватная пересылка сохранена."
            if receipt:
                return "🔒 Не удалось завершить сохранение. Проверьте приватный режим."
            return "🔒 Приватная пересылка принята."
        return receipt or "Пересылка принята"


def publish_forward(
    db: Connection, vault: Path, identifier: UUID, now: datetime
) -> str:
    row = db.execute(
        "SELECT path,content,verified FROM article_jobs WHERE note_id=%s", (identifier,)
    ).fetchone()
    assert row
    path, content, verified = row
    progress = Progress(db, vault, identifier, verified)
    private = not allowed(db, vault, identifier)
    posts = db.execute(
        "SELECT post,path,embed,reason,message_id FROM forward_parts WHERE note_id=%s ORDER BY message_id",
        (identifier,),
    ).fetchall()
    missing = [
        f"Пропущено вложение №{index} — {reason}"
        for index, (_, _, _, reason, _) in enumerate(posts, 1)
        if reason
    ]
    choice = uuid4() if missing else None
    if not any(post["text"].strip() or asset for post, asset, *_ in posts):
        receipt = (
            ("🔒 " if private else "")
            + "Нет доступного содержимого для сохранения.\n"
            + "\n".join(missing)
        )
        if not private:
            receipt += "\n" + (
                posts[0][0]["url"] or posts[0][0]["author"] or "Автор скрыт"
            )
        with db.transaction():
            db.execute(
                "UPDATE telegram_captures SET pending_text=NULL,answered=true WHERE note_id=%s",
                (identifier,),
            )
            db.execute(
                "UPDATE article_jobs SET receipt=%s,choice=%s WHERE note_id=%s",
                (receipt, choice, identifier),
            )
        return receipt
    if not content:
        first = posts[0][0]
        fields = {
            k: v
            for k, v in first.items()
            if k not in ("text", "markdown", "links") and v
        }
        fields.update(
            id=str(identifier),
            type="forward",
            source="telegram",
            saved_at=now.isoformat(),
            private=private,
            version=1,
        )
        title = (
            re.split(
                r"(?i)https?://|\S*(?:token|password|secret|key)=|\S*\?\S*=",
                first["text"].strip().partition("\n")[0],
                maxsplit=1,
            )[0].strip()
            or "Пересылка"
        )
        name = material_name(
            vault,
            identifier,
            "" if private else f"{first['published'][:10]} {title}",
            "Пересылка",
            TELEGRAM,
        )
        path = str(TELEGRAM / name)
        summary = f"[[05 Конспекты/{identifier}-v1]]"
        fields["summary_link"] = summary
        body = [
            "## Публикация",
            escape(first["author"]) or "Автор скрыт",
            first["url"] or "Ссылка недоступна",
        ]
        for index, (post, asset, embed, reason, message_id) in enumerate(posts, 1):
            body.append(post["markdown"])
            if asset:
                body.append(("!" if embed else "") + f"[[{asset}]]")
            elif reason:
                body.append(
                    f"Пропущено вложение №{index} — {reason} ^missing-{message_id}"
                )
        body.append("!" + summary)
        content = task_markdown(fields, "\n\n".join(body))
        with db.transaction():
            db.execute(
                "UPDATE article_jobs SET path=%s, content=%s WHERE note_id=%s",
                (path, content, identifier),
            )
            db.execute(
                "UPDATE telegram_captures SET private=%s WHERE note_id=%s",
                (private, identifier),
            )
    try:
        raw = content.encode()
        properties, body_text = frontmatter(raw)
        target = Path(path)
        if private and not properties["private"]:
            target, raw = restrict_prepared(progress, target, properties, body_text)
        check_identity(vault, target, identifier)
        publish_files(progress, private)
        if not private and not allowed(db, vault, identifier):
            raise OSError("Access changed")
        progress.publish(target, raw)
        receipt = (
            ("🔒 " if private else "")
            + "Пересылка сохранена на сервере\n"
            + target.name
            + "".join("\n" + item for item in missing)
        )
        with db.transaction():
            db.execute("DELETE FROM article_images WHERE note_id=%s", (identifier,))
            db.execute(
                "UPDATE telegram_captures SET pending_text=NULL,answered=true WHERE note_id=%s",
                (identifier,),
            )
            db.execute(
                "UPDATE article_jobs SET receipt=%s,choice=%s WHERE note_id=%s",
                (receipt, choice, identifier),
            )
    except OSError:
        receipt = (
            "Запись пересылки не подтверждена. Проверьте файлы и перезапустите бота."
        )
        db.execute(
            "UPDATE article_jobs SET receipt=%s,partial=true WHERE note_id=%s",
            (receipt, identifier),
        )
    return receipt


async def process_forward(
    bot: Bot, db: Connection, vault: Path, identifier: UUID, now: datetime
) -> str:
    await receive(bot, db, vault, identifier)
    preview = await asyncio.to_thread(retry_preview, db, identifier)
    if preview:
        return preview
    return await asyncio.to_thread(publish_forward, db, vault, identifier, now)


def retry_preview(db: Connection, identifier: UUID) -> str | None:
    row = db.execute(
        "SELECT previous FROM article_jobs WHERE note_id=%s", (identifier,)
    ).fetchone()
    if not row or not row[0]:
        return None
    additions = db.execute(
        """SELECT message_id,embed,path FROM forward_parts JOIN article_images USING(note_id,path)
        WHERE note_id=%s ORDER BY message_id""",
        (identifier,),
    ).fetchall()
    text = "Файлы по-прежнему недоступны."
    previous = row[0]
    if additions:
        names = ", ".join(Path(item[2]).name for item in additions)
        text = f"Получены вложения — {names}. Добавить их вместо отметок о пропуске?"
    else:
        previous = None
    db.execute(
        "UPDATE article_jobs SET choice=%s,receipt=%s,previous=%s WHERE note_id=%s",
        (uuid4(), text, previous, identifier),
    )
    return text


def visible_receipt(db: Connection, vault: Path, identifier: UUID, receipt: str) -> str:
    row = db.execute(
        """SELECT path,partial,private FROM article_jobs JOIN telegram_captures USING(note_id)
        WHERE note_id=%s""",
        (identifier,),
    ).fetchone()
    if not row:
        return "Не удалось проверить результат."
    path, partial, private = row
    if partial or private or allowed(db, vault, identifier, bookmark=bool(path)):
        return receipt
    if path:
        return "🔒 Пересылка сохранена. Для просмотра включите приватный режим."
    return "🔒 Нет доступного содержимого для сохранения."


def forward_controls(db: Connection, identifier: UUID) -> InlineKeyboardMarkup | None:
    row = db.execute(
        "SELECT choice,previous,path,partial FROM article_jobs WHERE note_id=%s",
        (identifier,),
    ).fetchone()
    if not row or row[3]:
        return None
    rows = []
    if row[2]:
        rows.append(
            [
                button("Открыть материал", "open", identifier),
                button("Напомнить", "remind", identifier),
            ]
        )
        rows.append(
            [
                action_button("Добавить мысль", "thought", identifier),
                action_button("Связать с проектом", "projects0", identifier),
            ]
        )
        if db.execute(
            "SELECT 1 FROM forward_parts WHERE note_id=%s AND post->>'links'<>'' LIMIT 1",
            (identifier,),
        ).fetchone():
            rows.append([action_button("Выбрать ссылки", "links", identifier)])
    if row[0]:
        actions = (
            [("add", "Добавить вложения"), ("no", "Отмена")]
            if row[1]
            else [("retry", "Повторить вложения")]
        )
        for action, label in actions:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=label, callback_data=f"fw:{action}:{row[0].hex}"
                    )
                ]
            )
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def choose_attachment(session: TaskSession, data: str) -> str:
    _, action, token = data.split(":")
    try:
        with psycopg.connect(session.database) as db:
            row = db.execute(
                """SELECT note_id,path,previous,private FROM article_jobs JOIN telegram_captures USING(note_id)
                 WHERE scope='forward' AND bot_id=%s AND chat_id=%s AND choice=%s AND notified FOR UPDATE""",
                (session.bot_id, session.owner_id, UUID(token)),
            ).fetchone()
            if not row or bool(row[2]) != (action != "retry"):
                return "Выбор закрыт."
            identifier, path, previous, private = row
            if (
                private
                or not allowed(db, session.vault, identifier, bookmark=bool(path))
            ) and not privacy_mode(db, session.bot_id, session.owner_id)[0]:
                return "🔒 Проверьте доступ и включите приватный режим."
            current = None
            if path:
                check_identity(session.vault, Path(path), identifier)
                current = read_document(session.vault, Path(path)).decode()
                fields, _ = frontmatter(current.encode())
                if (
                    fields.get("id") != str(identifier)
                    or fields.get("type") != "forward"
                ):
                    raise OSError("Source changed")
            if action == "retry":
                db.execute(
                    "UPDATE forward_parts SET reason=NULL WHERE note_id=%s AND path IS NULL",
                    (identifier,),
                )
                db.execute(
                    "UPDATE article_jobs SET previous=%s,choice=NULL,notified=false,receipt=NULL WHERE note_id=%s",
                    (current, identifier),
                )
                return "Повторю получение пропущенных вложений."
            if action == "no":
                db.execute(
                    """UPDATE forward_parts SET path=NULL,embed=NULL,size=NULL,digest=NULL,reason=%s
                WHERE note_id=%s AND path IN(SELECT path FROM article_images WHERE note_id=%s)""",
                    (UNAVAILABLE, identifier, identifier),
                )
                result = "Дополнение отменено."
            else:
                additions = db.execute(
                    """SELECT message_id,embed,path FROM forward_parts JOIN article_images USING(note_id,path)
                WHERE note_id=%s ORDER BY message_id""",
                    (identifier,),
                ).fetchall()
                updated = previous
                for message_id, embed, asset in additions:
                    replacement = ("!" if embed else "") + f"[[{asset}]]"
                    updated, count = re.subn(
                        rf"(?m)^Пропущено вложение №\d+ — [^\n]+ \^missing-{message_id}$",
                        replacement,
                        updated,
                    )
                    if count != 1:
                        raise OSError("Ambiguous insertion point")
                if current not in (previous, updated):
                    raise OSError("Source changed")
                publish_files(Progress(db, session.vault, identifier), private)
                if current != updated:
                    replace_document(
                        session.vault, Path(path), previous.encode(), updated.encode()
                    )
                if read_document(session.vault, Path(path)) != updated.encode():
                    raise OSError("Unverified publication")
                db.execute(
                    "UPDATE article_jobs SET content=%s WHERE note_id=%s",
                    (updated, identifier),
                )
                result = "Вложения добавлены."
            db.execute("DELETE FROM article_images WHERE note_id=%s", (identifier,))
            db.execute(
                "UPDATE article_jobs SET choice=NULL,previous=NULL,receipt=%s WHERE note_id=%s",
                (result, identifier),
            )
            return result
    except (ValueError, OSError, TypeError, YAMLError, OverflowError, RecursionError):
        return "Не удалось подтвердить дополнение. Проверьте файлы и версию материала."
