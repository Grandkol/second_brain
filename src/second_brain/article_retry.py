from pathlib import Path
from uuid import UUID, uuid4

import psycopg
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from ruamel.yaml.error import YAMLError

from second_brain import material_policy
from second_brain.article_access import allowed, collection_access, grant
from second_brain.article_documents import Receipt
from second_brain.sources import FORMATS, METADATA_ONLY, identify
from second_brain.task_versions import Connection
from second_brain.tasks import frontmatter
from second_brain.vault import read_document


def controls(db: Connection, identifier: UUID) -> InlineKeyboardMarkup | None:
    row = db.execute(
        "SELECT choice,private,url,article_plan->>'source_kind',content,partial,previous FROM article_jobs JOIN telegram_captures USING(note_id) WHERE note_id=%s",
        (identifier,),
    ).fetchone()
    if (
        row
        and row[4]
        and not row[5]
        and not row[6]
        and frontmatter(row[4].encode())[0].get("type") == "article"
    ):
        from second_brain.source_revisions import controls as revision_buttons

        return revision_buttons(identifier)
    if not row or not row[0]:
        return None
    actions = [("auto", "Попробовать снова"), ("keep", "Оставить ссылку")]
    if row[1]:
        actions = [
            ("keep", "Оставить ссылку"),
            ("text", "Только текст"),
            ("images", "Текст и изображения"),
        ]
    if row[1] and (not material_policy.WEB_IMAGES or row[3] in METADATA_ONLY):
        actions.pop()
    if identify(row[2]) != "article":
        actions.append(("format", "Изменить способ"))
    markup = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=label, callback_data=f"book:{action}:{row[0].hex}"
                )
            ]
            for action, label in actions
        ]
    )
    if row[4] and not row[5] and not row[6]:
        from second_brain.source_revisions import controls as revision_buttons

        markup.inline_keyboard.extend(revision_buttons(identifier).inline_keyboard)
    return markup


def choose(
    database: str, vault: Path, bot_id: int, owner_id: int, data: str
) -> str | Receipt:
    _, action, token = data.split(":")
    with psycopg.connect(database) as db:
        row = db.execute(
            """
            SELECT note_id, path, private, url, article_plan->>'source_kind',collection_id FROM article_jobs JOIN telegram_captures USING(note_id)
            WHERE bot_id=%s AND chat_id=%s AND choice=%s AND scope<>'forward' AND notified FOR UPDATE
        """,
            (bot_id, owner_id, UUID(token)),
        ).fetchone()
        if not row:
            return "Выбор уже обработан."
        identifier, path, private, url, kind, parent = row
        if parent and (
            not collection_access(db, vault, parent)
            or (not private and not allowed(db, vault, identifier, bookmark=True))
        ):
            return "🔒 Условия доступа изменились. Проверьте материал в хранилище."
        if action == "format" and kind and identify(url) != "article":
            kind = identify(url) if kind == "article" else "article"
            db.execute(
                "UPDATE telegram_captures SET article_plan=jsonb_set(article_plan,'{source_kind}',to_jsonb(%s::text)) WHERE note_id=%s",
                (kind, identifier),
            )
            db.execute(
                "UPDATE article_jobs SET choice=%s WHERE note_id=%s",
                (uuid4(), identifier),
            )
            return Receipt(
                ("🔒 " if private else "")
                + FORMATS[kind][0]
                + " · Подтвердите загрузку или оставьте ссылку.",
                controls(db, identifier),
            )
        if action == "keep":
            db.execute(
                "UPDATE article_jobs SET choice=NULL WHERE note_id=%s", (identifier,)
            )
            return "Закладка оставлена без загрузки."
        if (
            action == "images"
            and (not material_policy.WEB_IMAGES or kind in METADATA_ONLY)
        ) or action not in (("text", "images") if private else ("auto",)):
            return "Проверьте режим доступа."
        permission = (
            grant(db, vault, identifier, bookmark=True)
            if private or allowed(db, vault, identifier, bookmark=True)
            else None
        )
        db.execute(
            """UPDATE article_jobs SET choice=NULL,previous=COALESCE(previous, content),content=NULL,
            receipt=NULL,notified=false,started=false,scope=%s,grant_token=%s WHERE note_id=%s""",
            (action, permission, identifier),
        )
        db.execute("DELETE FROM article_images WHERE note_id=%s", (identifier,))
        return f"Загрузка начнётся для закладки {Path(path).name}."


def preserve(previous: str, fields: dict[str, object], body: str) -> str:
    """Replace the generated notice while retaining the owner's bookmark contents."""
    previous_fields, text = frontmatter(previous.encode())
    reason = str(previous_fields.pop("reason", ""))
    if reason and text.startswith(reason):
        text = text[len(reason) :]
    for key, value in previous_fields.items():
        fields.setdefault(key, value)
    if text and not text.startswith("\n"):
        text = "\n\n" + text
    return body + text


def changed(
    db: Connection,
    vault: Path,
    identifier: UUID,
    path: Path,
    url: str,
    *,
    access: bool = False,
) -> str:
    current = read_document(vault, path)
    try:
        fields, _ = frontmatter(current)
        if (
            fields.get("type") != "bookmark"
            or fields.get("id") != str(identifier)
            or fields.get("url") != url
            or not isinstance(fields.get("private"), bool)
        ):
            raise ValueError
    except (ValueError, TypeError, YAMLError, OverflowError, RecursionError):
        raise OSError("Unrecognized bookmark") from None
    receipt = f"Закладка {path.name} изменилась. Правки сохранены. Новая загрузка дополнит изменённую закладку."
    if access:
        receipt = f"Изменились условия доступа к закладке {path.name}. Выберите заново, как её дополнить."
    with db.transaction():
        db.execute(
            """UPDATE article_jobs SET previous=%s,choice=%s,receipt=%s
               WHERE note_id=%s""",
            (current.decode(), uuid4(), receipt, identifier),
        )
        if fields["private"] or not allowed(db, vault, identifier, bookmark=True):
            db.execute(
                "UPDATE telegram_captures SET private=true WHERE note_id=%s",
                (identifier,),
            )
    return receipt
