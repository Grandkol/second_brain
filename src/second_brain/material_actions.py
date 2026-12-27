"""Owner-confirmed relations on saved materials."""

import asyncio
import re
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

from second_brain.article_documents import check_identity, source_link
from second_brain.article_paths import NOTES
from second_brain.notes import Note, View, private_reply, read_note, valid_reply
from second_brain.privacy import open_folder, open_sources
from second_brain.task_versions import Connection, TaskSession
from second_brain.task_write import patch_header, replace_document
from second_brain.tasks import frontmatter
from second_brain.vault import publish_file, read_document, task_markdown, walk_active

PROJECTS = Path("03 Проекты")
STALE = View("Проверьте доступ и актуальные версии файлов. Откройте материал заново.")
INVALID = (
    ValueError,
    TypeError,
    KeyError,
    OSError,
    YAMLError,
    OverflowError,
    RecursionError,
)


def action_button(label: str, action: str, token: UUID) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=label, callback_data=f"mat:{action}:{token.hex}")


def forward_actions(
    db: Connection, identifier: UUID
) -> list[list[InlineKeyboardButton]]:
    from second_brain.source_revisions import pending_forward

    rows = [
        [
            action_button("Добавить мысль", "thought", identifier),
            action_button("Связать с проектом", "projects0", identifier),
        ]
    ]
    if db.execute(
        "SELECT 1 FROM forward_parts WHERE note_id=%s AND post->>'links'<>'' LIMIT 1",
        (identifier,),
    ).fetchone():
        rows.append([action_button("Выбрать ссылки", "links", identifier)])
    pending = pending_forward(db, identifier)
    if pending and pending.markup:
        rows.extend(pending.markup.inline_keyboard)
    return rows


def projects(db: Connection, session: TaskSession, note: Note) -> list[Note]:
    vault = session.vault
    options = []
    if not (vault / PROJECTS).is_dir() or (vault / PROJECTS).is_symlink():
        return []
    for root, _, names in walk_active(vault / PROJECTS):
        for name in names:
            path = (root / name).relative_to(vault)
            if path.suffix.lower() != ".md" or re.search(
                r"[\[\]#|^\n\r]|\.sync-conflict-", str(path)
            ):
                continue
            try:
                raw = read_document(vault, path)
                fields, body = frontmatter(raw)
                identifier = UUID(str(fields["id"]))
                if identifier == note.identifier or not isinstance(
                    fields.get("private", False), bool
                ):
                    continue
                private = bool(fields.get("private")) or not open_folder(
                    vault, path.parent
                )
                if private and not note.private:
                    continue
                if (
                    not private
                    and ("source_id" in fields or "source_link" in fields)
                    and not open_sources(
                        vault, {identifier}, db, (session.bot_id, session.owner_id)
                    )
                ):
                    continue
                check_identity(vault, path, identifier)
                options.append(Note(identifier, path, raw, body, private))
            except INVALID:
                continue
    return sorted(options, key=lambda item: item.path)


def choose_project(db: Connection, session: TaskSession, note: Note, page: int) -> View:
    targets = projects(db, session, note)
    if not targets:
        return View(
            "Нет доступных проектов. Проверьте UUID и доступ в папке «03 Проекты»."
        )
    rows = []
    for target in targets[page : page + 10]:
        token = uuid4()
        db.execute(
            "INSERT INTO material_actions(token,note_id,version,project,project_version) VALUES(%s,%s,%s,%s,%s)",
            (token, note.identifier, note.version, target.identifier, target.version),
        )
        label = str(target.path.relative_to(PROJECTS).with_suffix(""))
        rows.append([action_button(target.lock + label, "bind", token)])
    if len(targets) > page + 10:
        rows.append([action_button("Далее", f"projects{page + 10}", note.identifier)])
    return View(
        note.lock + "Выберите проект. Для следующей связи откройте список заново.",
        InlineKeyboardMarkup(inline_keyboard=rows),
    )


def bind(db: Connection, session: TaskSession, token: UUID) -> View:
    row = db.execute(
        """SELECT note_id,version,project,project_version FROM material_actions
        JOIN telegram_captures USING(note_id) WHERE bot_id=%s AND chat_id=%s AND token=%s AND project IS NOT NULL FOR UPDATE""",
        (session.bot_id, session.owner_id, token),
    ).fetchone()
    if not row:
        return STALE
    identifier, version, project, target_version = row
    db.execute("DELETE FROM material_actions WHERE token=%s", (token,))
    note = read_note(db, session, identifier, article=True)
    if note.version != version:
        return STALE
    for target in projects(db, session, note):
        if target.identifier == project and target.version == target_version:
            fields, body = frontmatter(note.raw)
            ids = fields.get("project_ids", [])
            links = fields.get("projects", [])
            if (
                not isinstance(ids, list)
                or not isinstance(links, list)
                or len(links) != len(ids)
            ):
                return STALE
            if str(project) in ids:
                return View("Связь уже есть.")
            changes: dict[str, object] = {
                "project_ids": [*ids, str(project)],
                "projects": [*links, source_link(session.vault, target.path)],
            }
            updated = patch_header(note.raw, changes)
            if frontmatter(updated) != ({**fields, **changes}, body):
                return STALE
            replace_document(session.vault, note.path, note.raw, updated)
            if read_document(session.vault, note.path) != updated:
                return STALE
            return View(
                note.lock + "Проект связан с материалом.",
                InlineKeyboardMarkup(
                    inline_keyboard=[
                        [action_button("Связать с проектом", "projects0", identifier)]
                    ]
                ),
            )
    return STALE


def thought_options(note: Note) -> View:
    identifier = note.identifier
    return View(
        note.lock + "Где сохранить мысль?",
        InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    action_button("Комментарий", "comment", identifier),
                    action_button("Отдельная заметка", "separate", identifier),
                ]
            ]
        ),
    )


def decide(session: TaskSession, data: str) -> View:
    _, action, raw = data.split(":")
    identifier = UUID(raw)
    with psycopg.connect(session.database) as db:
        if action == "bind":
            return bind(db, session, identifier)
        note = read_note(db, session, identifier, article=True)
        if action == "thought":
            return thought_options(note)
        if action in ("comment", "separate"):
            prompt = (
                "Ответьте на это сообщение текстом отдельной заметки."
                if action == "separate"
                else "Ответьте на это сообщение текстом комментария к публикации."
            )
            return View(note.lock + prompt, ForceReply(force_reply=True))
        return choose_project(db, session, note, int(action[8:]))


def remember_question(session: TaskSession, data: str, prompt: int) -> None:
    _, action, raw = data.split(":")
    identifier = UUID(raw)
    with psycopg.connect(session.database) as db:
        note = read_note(db, session, identifier, article=True)
        db.execute(
            """INSERT INTO material_actions(token,note_id,version,prompt_id,separate)
            VALUES(%s,%s,%s,%s,%s)""",
            (uuid4(), identifier, note.version, prompt, action == "separate"),
        )


def thought(session: TaskSession, message: Message) -> View | None:
    question = message.reply_to_message
    assert question is not None
    with psycopg.connect(session.database) as db:
        row = db.execute(
            """SELECT token,note_id,version,separate,done,message_id FROM material_actions
            JOIN telegram_captures USING(note_id) WHERE bot_id=%s AND chat_id=%s AND prompt_id=%s FOR UPDATE""",
            (session.bot_id, session.owner_id, question.message_id),
        ).fetchone()
        if not row:
            return None
        token, identifier, version, separate, done, source_message = row
        if done or not valid_reply(message, session):
            return STALE
        note = read_note(db, session, identifier, article=True)
        if note.version != version:
            return STALE
        if not message.text or not message.text.strip():
            return View("Ответьте на вопрос бота непустым текстом.")
        private = private_reply(db, session, message) or note.private
        if separate:
            path = NOTES / f"Заметка {token}.md"
            try:
                private = private or not open_folder(session.vault, NOTES)
            except FileNotFoundError:
                pass
            check_identity(session.vault, path, token)
            fields = {
                "id": str(token),
                "private": private,
                "source": "telegram",
                "created": message.date.isoformat(),
                "source_id": str(identifier),
                "source_link": source_link(session.vault, note.path),
            }
            publish_file(
                session.vault, path, task_markdown(fields, message.text).encode()
            )
            db.execute(
                """INSERT INTO telegram_captures(bot_id,chat_id,message_id,note_id,created,answered,private,reply_to)
                VALUES(%s,%s,%s,%s,%s,true,%s,%s)""",
                (
                    session.bot_id,
                    session.owner_id,
                    message.message_id,
                    token,
                    message.date,
                    private,
                    source_message,
                ),
            )
            result = "Отдельная заметка сохранена."
        else:
            if private and not note.private:
                raise ValueError("Private comment cannot enter public note")
            updated = note.raw + ("\n\n## Мой комментарий\n\n" + message.text).encode()
            replace_document(session.vault, note.path, note.raw, updated)
            if read_document(session.vault, note.path) != updated:
                raise OSError("Unverified comment")
            result = "Комментарий сохранён."
        db.execute("UPDATE material_actions SET done=true WHERE token=%s", (token,))
        return View(("🔒 " if private else "") + result)


async def material_action(bot: Bot, session: TaskSession, data: str | Message) -> bool:
    try:
        if isinstance(data, str):
            view: View | None = await asyncio.to_thread(decide, session, data)
        else:
            view = await asyncio.to_thread(thought, session, data)
    except INVALID:
        view = STALE
    if not view:
        return False
    sent = await bot.send_message(
        session.owner_id,
        view.text,
        reply_markup=view.markup,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )
    if isinstance(data, str) and isinstance(view.markup, ForceReply):
        await asyncio.to_thread(remember_question, session, data, sent.message_id)
    return True
