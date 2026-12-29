"""Owner-only Telegram views of captured Markdown notes."""

import asyncio
from datetime import datetime
from pathlib import Path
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

from second_brain import graph_chat, material_policy, note_analysis
from second_brain.ai import AI
from second_brain.material_actions import forward_actions
from second_brain.note_reminders import (
    answer_time,
    initialize_reminders,
    publish,
    remember_time,
    reminder,
)
from second_brain.notes import (
    Note,
    View,
    button,
    note_buttons,
    private_reply,
    read_note,
    read_subject,
    source_address,
    valid_reply,
)
from second_brain.privacy import privacy_mode
from second_brain.task_versions import Connection, TaskSession
from second_brain.task_views import with_return
from second_brain.task_write import replace_document
from second_brain.tasks import frontmatter, read_task

PROMPT = "Ответьте на это сообщение новым текстом заметки. Перед сохранением вы сможете сравнить оба варианта."
OBSIDIAN = (
    "Правку нельзя целиком и безопасно сверить в чате. Исправьте текст в Obsidian."
)
STALE = "Эта правка устарела. Откройте заметку заново."
BLOCKED = "🔒 Приватную правку нельзя записать в открытую заметку. Отметьте её приватной в Obsidian и начните правку заново."
SAVED = "✅ Заметка сохранена"


def navigate(session: TaskSession, data: str, now: datetime, zone: str) -> View:
    _, action, token = data.split(":")
    identifier = UUID(hex=token)
    with psycopg.connect(session.database) as db:
        if action == "recover":
            return publish(db, session, identifier, now, recovery=True)
        if action in ("remind", "morning", "evening", "custom", "confirm", "abort"):
            return reminder(db, session, identifier, action, now, zone)
        if action.startswith("read"):
            return source_view(db, session, identifier, int(action[4:] or 0))
        if action in ("save", "cancel"):
            return decide(db, session, identifier, cancel=action == "cancel")
        note = (
            read_note(db, session, identifier)
            if action == "edit"
            else read_subject(db, session, identifier)
        )
        if action.startswith("open"):
            return page(db, note, int(action[4:] or 0), article=note.article)
    if action == "edit":
        if not note.editable:
            return View(note.lock + OBSIDIAN)
        return View(
            note.lock + PROMPT, ForceReply(force_reply=True), (identifier, note.private)
        )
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
    return View(STALE)


def source_view(db: Connection, session: TaskSession, token: UUID, index: int) -> View:
    row = db.execute(
        """SELECT task_id,path,version FROM task_actions
        WHERE bot_id=%s AND owner_id=%s AND token=%s AND action='open'""",
        (session.bot_id, session.owner_id, token),
    ).fetchone()
    if not row:
        return View("Откройте задачу заново через /tasks.")
    try:
        task = read_task(session.vault, Path(row[1]))
        if task.id != row[0] or task.version != row[2]:
            raise ValueError("Stale task")
        source = UUID(str(task.properties["source_id"]))
        article = bool(
            db.execute(
                "SELECT 1 FROM article_jobs WHERE note_id=%s", (source,)
            ).fetchone()
        )
        note = read_note(db, session, source, article=article)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        YAMLError,
        OverflowError,
        RecursionError,
    ):
        return View(
            "Источник недоступен или задача изменилась. Проверьте файл в Obsidian.",
            InlineKeyboardMarkup(inline_keyboard=[[back_to_task(token)]]),
        )
    return page(db, note, index, token, article and not note.forwarded)


def back_to_task(token: UUID) -> InlineKeyboardButton:
    return InlineKeyboardButton(text="К задаче", callback_data=f"act:{token.hex}")


def page(
    db: Connection,
    note: Note,
    index: int,
    task_token: UUID | None = None,
    article: bool = False,
) -> View:
    identifier = note.identifier
    if article:
        from second_brain.source_revisions import controls

        fields, _ = frontmatter(note.raw)
        url = source_address(fields.get("url"))
        markup = controls(identifier)
        if task_token:
            markup.inline_keyboard.append([back_to_task(task_token)])
        return View(note.lock + "🔗 " + (url or "Ссылка недоступна"), markup)
    action = "read" if task_token else "open"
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
            pages.append(
                button("Предыдущая", f"{action}{index - 1}", task_token or identifier)
            )
        if index + 1 < len(chunks):
            pages.append(
                button("Далее", f"{action}{index + 1}", task_token or identifier)
            )
        rows.append(pages)
    if note.forwarded:
        from second_brain.source_revisions import buttons, summary_button

        rows.extend(buttons(identifier, history="История версий").inline_keyboard)
        if material_policy.SOURCE_SUMMARIES:
            rows.append([summary_button(identifier)])
        rows.extend(forward_actions(db, identifier))
    rows.append([button("🔔 Напомнить", "remind", identifier)])
    if task_token:
        rows.append([back_to_task(task_token)])
    else:
        if not note.forwarded:
            rows.append([button("Исправить текст", "edit", identifier)])
            if actions := note_analysis.controls(db, note):
                rows.append(actions)
        rows.append([button("Сведения о файле", f"info{index}", identifier)])
        rows.append([button("Назад", "back", identifier)])
    title = "📄 Пересылка" if note.forwarded else "📝 Заметка"
    return View(
        f"{note.lock}{title}{position}\n\n{chunks[index]}",
        InlineKeyboardMarkup(inline_keyboard=rows),
    )


def initialize_edits(db: Connection) -> None:
    initialize_reminders(db)
    note_analysis.initialize(db)
    db.execute("""CREATE TABLE IF NOT EXISTS note_edits (
        bot_id bigint NOT NULL, owner_id bigint NOT NULL, prompt_id bigint NOT NULL,
        note_id uuid NOT NULL, token uuid UNIQUE, version text, replacement text,
        closed boolean NOT NULL DEFAULT false, PRIMARY KEY(bot_id,owner_id,prompt_id)
    )""")
    db.execute(
        "ALTER TABLE note_edits ADD COLUMN IF NOT EXISTS private boolean NOT NULL DEFAULT true"
    )


def remember(
    session: TaskSession, identifier: UUID, private: bool, prompt: int
) -> None:
    with psycopg.connect(session.database) as db:
        db.execute(
            """UPDATE note_edits SET closed=true, replacement=NULL
            WHERE bot_id=%s AND owner_id=%s AND note_id=%s AND NOT closed""",
            (session.bot_id, session.owner_id, identifier),
        )
        db.execute(
            """INSERT INTO note_edits(bot_id,owner_id,prompt_id,note_id,private)
            VALUES (%s,%s,%s,%s,%s)""",
            (session.bot_id, session.owner_id, prompt, identifier, private),
        )


def propose(
    session: TaskSession, message: Message, now: datetime, zone: str
) -> View | None:
    question = message.reply_to_message
    assert question is not None
    key = session.bot_id, session.owner_id, question.message_id
    with psycopg.connect(session.database) as db:
        row = db.execute(
            """SELECT note_id,closed,token,private FROM note_edits
            WHERE bot_id=%s AND owner_id=%s AND prompt_id=%s FOR UPDATE""",
            key,
        ).fetchone()
        if not row:
            if question.text in (PROMPT, "🔒 " + PROMPT):
                return View(STALE)
            return answer_time(db, session, message, now, zone)
        if row[1] or row[2] or not valid_reply(message, session):
            return View(STALE)
        note = read_note(db, session, row[0])
        replacement = message.text
        if not replacement or not replacement.strip():
            return View("Ответьте на вопрос бота непустым текстом.")
        if (private_reply(db, session, message) or row[3]) and not note.private:
            db.execute(
                "UPDATE note_edits SET closed=true WHERE bot_id=%s AND owner_id=%s AND prompt_id=%s",
                key,
            )
            return View(BLOCKED)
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
        """UPDATE note_edits SET token=%s,version=%s,replacement=%s,private=%s
        WHERE bot_id=%s AND owner_id=%s AND prompt_id=%s""",
        (token, note.version, replacement, note.private, *key),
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
        """SELECT note_id,version,replacement,prompt_id,private FROM note_edits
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
    if not note.private and (
        row[4] or privacy_mode(db, session.bot_id, session.owner_id)[0]
    ):
        db.execute(
            "UPDATE note_edits SET closed=true,replacement=NULL WHERE token=%s",
            (token,),
        )
        return View(BLOCKED)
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


async def show_note(
    bot: Bot,
    session: TaskSession,
    event: str | Message,
    now: datetime,
    zone: str,
    *,
    back: str = "",
    ai: AI | None = None,
) -> bool:
    view: View | None
    try:
        if isinstance(event, str):
            _, action, token = event.split(":")
            if ai and action in ("structure", "develop", "apply", "discard"):
                view = await asyncio.to_thread(
                    note_analysis.analyze, ai, action, UUID(hex=token)
                )
            else:
                view = await asyncio.to_thread(navigate, session, event, now, zone)
        else:
            view = await asyncio.to_thread(propose, session, event, now, zone)
        if not view:
            return False
    except (
        ValueError,
        TypeError,
        KeyError,
        YAMLError,
        RecursionError,
        OverflowError,
        OSError,
    ):
        view = View(
            "Не удалось проверить заметку. Проверьте доступ, UUID и конфликтные копии в Obsidian."
        )
    graph_button = None
    shortcut = None
    if (
        isinstance(event, str)
        and action.startswith("open")
        and isinstance(view.markup, InlineKeyboardMarkup)
    ):
        graph_button = await asyncio.to_thread(
            graph_chat.available, session, UUID(hex=token)
        )
        if graph_button:
            view.markup.inline_keyboard.append([graph_button])
        from second_brain import graph_review

        shortcut = await asyncio.to_thread(
            graph_review.opened, session, UUID(hex=token)
        )
        if shortcut:
            view.markup.inline_keyboard.extend(shortcut.rows)
    sent = await bot.send_message(
        session.owner_id,
        view.text,
        reply_markup=with_return(view.markup, back)
        if isinstance(view.markup, InlineKeyboardMarkup)
        else view.markup,
        parse_mode=None,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )
    if graph_button:
        await asyncio.to_thread(graph_chat.bind, session, graph_button, sent.message_id)
    if shortcut:
        await asyncio.to_thread(shortcut.bind, session, sent.message_id)
    if view.reminder:
        await asyncio.to_thread(remember_time, session, view.reminder, sent.message_id)
    if view.editing:
        await asyncio.to_thread(remember, session, *view.editing, sent.message_id)
    return True
