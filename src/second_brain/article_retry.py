from pathlib import Path
from uuid import UUID, uuid4

import psycopg
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from ruamel.yaml.error import YAMLError

from second_brain.article_access import allowed, grant
from second_brain.task_versions import Connection
from second_brain.tasks import frontmatter
from second_brain.vault import read_document


def controls(db: Connection, identifier: UUID) -> InlineKeyboardMarkup | None:
    row = db.execute(
        "SELECT choice,private FROM article_jobs JOIN telegram_captures USING(note_id) WHERE note_id=%s",
        (identifier,),
    ).fetchone()
    if not row or not row[0]:
        return None
    actions = [("auto", "Попробовать снова")]
    if row[1]:
        actions = [
            ("keep", "Оставить ссылку"),
            ("text", "Только текст"),
            ("images", "Текст и изображения"),
        ]
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=label, callback_data=f"book:{action}:{row[0].hex}"
                )
            ]
            for action, label in actions
        ]
    )


def choose(database: str, vault: Path, bot_id: int, owner_id: int, data: str) -> str:
    _, action, token = data.split(":")
    with psycopg.connect(database) as db:
        row = db.execute(
            """
            SELECT note_id, path, private FROM article_jobs JOIN telegram_captures USING(note_id)
            WHERE bot_id=%s AND chat_id=%s AND choice=%s AND scope<>'forward' AND notified FOR UPDATE
        """,
            (bot_id, owner_id, UUID(token)),
        ).fetchone()
        if not row:
            return "Выбор уже обработан."
        identifier, path, private = row
        if private == (action == "auto"):
            return "Проверьте режим доступа."
        if action == "keep":
            db.execute(
                "UPDATE article_jobs SET choice=NULL WHERE note_id=%s", (identifier,)
            )
            return "Закладка оставлена без загрузки."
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
