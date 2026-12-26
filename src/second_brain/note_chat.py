"""Owner-only Telegram views of captured Markdown notes."""

import asyncio
import re
from hashlib import sha256
from pathlib import Path
from typing import NamedTuple
from uuid import UUID, uuid4

import psycopg
from aiogram import Bot
from aiogram.types import (
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
)
from ruamel.yaml.error import YAMLError

from second_brain.privacy import open_folder
from second_brain.task_versions import Connection, TaskSession
from second_brain.task_write import replace_document
from second_brain.tasks import frontmatter
from second_brain.vault import read_document, walk_active

PROMPT = "Ответьте на это сообщение новым текстом заметки. Перед сохранением вы сможете сравнить оба варианта."
OBSIDIAN = (
    "Правку нельзя целиком и безопасно сверить в чате. Исправьте текст в Obsidian."
)
STALE = "Эта правка устарела. Откройте заметку заново."
SAVED = "✅ Заметка сохранена"


class Note(NamedTuple):
    identifier: UUID
    path: Path
    raw: bytes
    body: str
    private: bool

    @property
    def version(self) -> str:
        return sha256(f"{self.path}\0{self.private}\0".encode() + self.raw).hexdigest()

    @property
    def text(self) -> str:
        return re.split(r"\n\n(?=!\[\[|## Связи(?:\n|$))", self.body, maxsplit=1)[0]

    @property
    def editable(self) -> bool:
        # Only the plain text before separate attachments and the relations section
        # can be replaced. Do not remove inline links or Markdown structures.
        return (
            bool(self.text.strip())
            and len(self.text.encode("utf-16-le")) <= 8000
            and not re.search(
                r"\[|<[/a-zA-Z]|^\s*(?:#|---|~~~|`{3}|\|)", self.text, re.MULTILINE
            )
        )

    def updated(self, replacement: str) -> bytes:
        newline = "\r\n" if self.raw.split(b"\n", 1)[0].endswith(b"\r") else "\n"
        prefix, separator, body = self.raw.partition(
            (newline + "---" + newline).encode()
        )
        old = self.text.replace("\n", newline).encode()
        if not separator or not body.startswith(old):
            raise ValueError("Unsupported note format")
        return (
            prefix
            + separator
            + replacement.replace("\n", newline).encode()
            + body[len(old) :]
        )

    @property
    def lock(self) -> str:
        return "🔒 " if self.private else ""


def read_note(db: Connection, session: TaskSession, identifier: UUID) -> Note:
    capture = db.execute(
        """SELECT private FROM telegram_captures WHERE bot_id=%s AND chat_id=%s
        AND pending_text IS NULL AND article_plan IS NULL
        AND ((kind='note' AND note_id=%s) OR source_id=%s)
        AND NOT EXISTS (SELECT FROM article_jobs WHERE article_jobs.note_id=telegram_captures.note_id)""",
        (session.bot_id, session.owner_id, identifier, identifier),
    ).fetchone()
    if not capture:
        raise ValueError("Unknown note")
    found = None
    for folder, dirs, names in walk_active(session.vault):
        if folder == session.vault and ".trash" in dirs:
            dirs.remove(".trash")
        for name in names:
            path = (folder / name).relative_to(session.vault)
            if path.suffix.lower() != ".md":
                continue
            raw = read_document(session.vault, path)
            if identifier.hex.encode() not in raw.lower().replace(b"-", b""):
                continue
            fields, body = frontmatter(raw)
            if "id" not in fields or UUID(str(fields["id"])) != identifier:
                continue
            if (
                found
                or ".sync-conflict-" in name.lower()
                or fields.get("type", "note") != "note"
                or fields.get("source") != "telegram"
                or not isinstance(fields.get("private", False), bool)
            ):
                raise ValueError("Uncertain note")
            private = (
                capture[0]
                or fields.get("private")
                or not open_folder(session.vault, path.parent)
            )
            found = Note(identifier, path, raw, body, bool(private))
    if not found:
        raise ValueError("Missing note")
    return found


def button(label: str, action: str, identifier: UUID) -> InlineKeyboardButton:
    return InlineKeyboardButton(
        text=label, callback_data=f"n:{action}:{identifier.hex}"
    )


def note_buttons(
    identifier: UUID, markup: InlineKeyboardMarkup | None = None
) -> InlineKeyboardMarkup:
    rows = list(markup.inline_keyboard) if markup else []
    rows.append([button("Открыть заметку", "open", identifier)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


class View(NamedTuple):
    text: str
    markup: InlineKeyboardMarkup | ForceReply | None = None
    editing: UUID | None = None


def navigate(session: TaskSession, data: str) -> View:
    _, action, token = data.split(":")
    identifier = UUID(hex=token)
    with psycopg.connect(session.database) as db:
        if action in ("save", "cancel"):
            return decide(db, session, identifier, cancel=action == "cancel")
        note = read_note(db, session, identifier)
    if action == "edit":
        if not note.editable:
            return View(note.lock + OBSIDIAN)
        return View(note.lock + PROMPT, ForceReply(force_reply=True), identifier)
    if action == "back":
        return View(note.lock + SAVED, note_buttons(identifier))
    index = int(action[4:] or 0)
    if action.startswith("info"):
        return View(
            f"{note.lock}Сведения о файле\n\n{note.path}\nUUID {identifier}",
            InlineKeyboardMarkup(
                inline_keyboard=[[button("Назад", f"open{index}", identifier)]]
            ),
        )
    # Even a page consisting only of astral symbols fits in 4096 UTF-16 units.
    chunks = [note.body[i : i + 2000] for i in range(0, len(note.body), 2000)] or [""]
    if index >= len(chunks):
        index = 0
    rows = []
    position = ""
    if len(chunks) > 1:
        position = f" · {index + 1} из {len(chunks)}"
        pages = []
        if index:
            pages.append(button("Предыдущая", f"open{index - 1}", identifier))
        if index + 1 < len(chunks):
            pages.append(button("Далее", f"open{index + 1}", identifier))
        rows.append(pages)
    rows.append([button("Исправить текст", "edit", identifier)])
    rows.append([button("Сведения о файле", f"info{index}", identifier)])
    rows.append([button("Назад", "back", identifier)])
    return View(
        f"{note.lock}📝 Заметка{position}\n\n{chunks[index]}",
        InlineKeyboardMarkup(inline_keyboard=rows),
    )


def initialize_edits(db: Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS note_edits (
        bot_id bigint NOT NULL, owner_id bigint NOT NULL, prompt_id bigint NOT NULL,
        note_id uuid NOT NULL, token uuid UNIQUE, version text, replacement text,
        closed boolean NOT NULL DEFAULT false, PRIMARY KEY(bot_id,owner_id,prompt_id)
    )""")


def remember(session: TaskSession, identifier: UUID, prompt: int) -> None:
    with psycopg.connect(session.database) as db:
        db.execute(
            """UPDATE note_edits SET closed=true, replacement=NULL
            WHERE bot_id=%s AND owner_id=%s AND note_id=%s AND NOT closed""",
            (session.bot_id, session.owner_id, identifier),
        )
        db.execute(
            """INSERT INTO note_edits(bot_id,owner_id,prompt_id,note_id)
            VALUES (%s,%s,%s,%s)""",
            (session.bot_id, session.owner_id, prompt, identifier),
        )


def propose(session: TaskSession, message: Message) -> View | None:
    question = message.reply_to_message
    assert question is not None
    key = session.bot_id, session.owner_id, question.message_id
    with psycopg.connect(session.database) as db:
        row = db.execute(
            """SELECT note_id,closed,token FROM note_edits
            WHERE bot_id=%s AND owner_id=%s AND prompt_id=%s FOR UPDATE""",
            key,
        ).fetchone()
        if not row:
            return View(STALE) if question.text in (PROMPT, "🔒 " + PROMPT) else None
        if (
            row[1]
            or row[2]
            or question.from_user is None
            or question.from_user.id != session.bot_id
            or question.chat.id != session.owner_id
            or question.chat.type != "private"
            or question.forward_origin
            or message.forward_origin
        ):
            return View(STALE)
        note = read_note(db, session, row[0])
        replacement = message.text
        if not replacement or not replacement.strip():
            return View("Ответьте на вопрос бота непустым текстом.")
        return preview(db, key, note, replacement)


def preview(
    db: Connection,
    key: tuple[int, int, int],
    note: Note,
    replacement: str,
    warning: str = "",
) -> View:
    text = f"{note.lock}{warning}Сейчас\n\n{note.text}\n\nПосле правки\n\n{replacement}"
    if not note.editable or len(text.encode("utf-16-le")) > 8192:
        return View(note.lock + OBSIDIAN)
    token = uuid4()
    db.execute(
        """UPDATE note_edits SET token=%s,version=%s,replacement=%s
        WHERE bot_id=%s AND owner_id=%s AND prompt_id=%s""",
        (token, note.version, replacement, *key),
    )
    return View(
        text,
        InlineKeyboardMarkup(
            inline_keyboard=[
                [button("Сохранить правку", "save", token)],
                [button("Отмена", "cancel", token)],
            ]
        ),
    )


def decide(db: Connection, session: TaskSession, token: UUID, *, cancel: bool) -> View:
    row = db.execute(
        """SELECT note_id,version,replacement,prompt_id FROM note_edits
        WHERE bot_id=%s AND owner_id=%s AND token=%s AND NOT closed FOR UPDATE""",
        (session.bot_id, session.owner_id, token),
    ).fetchone()
    if not row:
        return View(STALE)
    if cancel:
        db.execute(
            "UPDATE note_edits SET closed=true,replacement=NULL WHERE token=%s",
            (token,),
        )
        return View("Правка отменена.", note_buttons(row[0]))
    note = read_note(db, session, row[0])
    if note.version != row[1]:
        return preview(
            db,
            (session.bot_id, session.owner_id, row[3]),
            note,
            row[2],
            "Файл изменился. Правка не записана. Сравните оба варианта ещё раз.\n\n",
        )
    replace_document(session.vault, note.path, note.raw, note.updated(row[2]))
    db.execute(
        "UPDATE note_edits SET closed=true,replacement=NULL WHERE token=%s", (token,)
    )
    return View(note.lock + "✅ Правка сохранена", note_buttons(note.identifier))


async def show_note(bot: Bot, session: TaskSession, event: str | Message) -> bool:
    view: View | None
    try:
        if isinstance(event, str):
            view = await asyncio.to_thread(navigate, session, event)
        else:
            view = await asyncio.to_thread(propose, session, event)
        if not view:
            return False
    except (
        ValueError,
        TypeError,
        YAMLError,
        RecursionError,
        OverflowError,
        OSError,
    ):
        view = View(
            "Не удалось проверить заметку. Проверьте доступ, UUID и конфликтные копии в Obsidian."
        )
    sent = await bot.send_message(
        session.owner_id,
        view.text,
        reply_markup=view.markup,
        parse_mode=None,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )
    if view.editing:
        await asyncio.to_thread(remember, session, view.editing, sent.message_id)
    return True
