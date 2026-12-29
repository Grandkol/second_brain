"""Publish an explicit selection of authorized turns through the Vault writer."""

import asyncio
import json
from dataclasses import asdict
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import psycopg
from aiogram import Bot
from aiogram.types import (
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
)
from psycopg.types.json import Jsonb

from second_brain import (
    chat_archive,
    chat_decisions,
    chat_history,
    chat_tasks,
    dialogues,
    task_batches,
)
from second_brain.ai import AI
from second_brain.ai_provider import Object
from second_brain.chat_history import Turn
from second_brain.privacy import privacy_mode
from second_brain.search_documents import Document, scan
from second_brain.summary_pages import Entry
from second_brain.task_versions import Connection
from second_brain.undo import record_creation
from second_brain.vault import AmbiguousNote, WriteFailure, save_document

FORMATS = {
    "answer": "Сохранить ответ",
    "all": "Вся переписка",
    "summary": "Итоги обсуждения",
    "decisions": "Только решения",
    "tasks": "Создать задачи",
}
REQUESTS = {
    "сохрани решения": "decisions",
    "сохрани итоги": "summary",
    "сохрани итоги обсуждения": "summary",
}
EDIT = "Ответьте на это сообщение полным исправленным текстом."


def register(
    ai: AI,
    identifier: UUID,
    private: bool,
    mode: bool,
    draft: Object,
    progress: task_batches.Progress | None = None,
) -> datetime:
    # Commit the approved payload and every identity before touching the Vault.
    created = ai.clock()
    with psycopg.connect(ai.session.database) as journal:
        journal.execute(
            """INSERT INTO telegram_captures
            (bot_id,chat_id,message_id,note_id,created,answered,private,voice_mode,chat_derived,chat_plan,batch,plan)
            VALUES (%s,%s,nextval('collection_messages'),%s,%s,true,%s,%s,true,%s,%s,%s)""",
            (
                *ai.owner[:2],
                identifier,
                created,
                private,
                mode,
                Jsonb(draft),
                Jsonb(True) if progress else None,
                Jsonb(asdict(progress)) if progress else None,
            ),
        )
    return created


def finish(db: Connection, identifier: UUID, recovered: bool) -> None:
    db.execute(
        "UPDATE telegram_captures SET chat_plan=NULL,chat_recovered=%s WHERE note_id=%s",
        (recovered, identifier),
    )


def write(
    db: Connection,
    ai: AI,
    identifier: UUID,
    private: bool,
    title: str,
    body: str,
    turn_ids: list[str],
    *,
    created: datetime | None = None,
) -> Path:
    recovered = created is not None
    if not created:
        created = register(
            ai,
            identifier,
            private,
            privacy_mode(db, *ai.owner[:2])[0],
            {"title": title, "body": body, "turns": turn_ids},
        )
    name, raw = save_document(
        ai.session.vault,
        created,
        f"# {title}\n\n{body}",
        identifier,
        resume=recovered,
        properties={
            "source": "chat",
            "chat_turn_ids": turn_ids,
            **({"private": True} if private else {}),
        },
    )
    path = Path("Inbox") / name
    record_creation(db, identifier, identifier, "note", path, raw)
    finish(db, identifier, recovered)
    return path


def recover(db: Connection, ai: AI) -> None:
    from second_brain import chat_policy

    if not chat_policy.ready(db, ai):
        return
    mode, _ = privacy_mode(db, *ai.owner[:2])
    pending = db.execute(
        """SELECT note_id,created,private,chat_plan FROM telegram_captures
        WHERE bot_id=%s AND chat_id=%s AND voice_mode=%s AND chat_plan IS NOT NULL
        AND NOT coalesce(plan ? 'undo',false) FOR UPDATE""",
        (*ai.owner[:2], mode),
    ).fetchall()
    for identifier, created, private, draft in pending:
        turns = draft["turns"]
        anchor = chat_history.load(db, ai, UUID(turns[0]))
        if not anchor:
            continue
        docs = scan(db, ai.session, chat=True).documents
        visible = chat_archive.visible(db, ai, anchor.private, docs)
        if not all(key in visible for key in turns):
            continue
        if "rows" in draft:
            rows = [task_batches.Entry(**row) for row in draft["rows"]]
            chat_tasks.publish(
                db,
                ai,
                anchor,
                private,
                rows,
                draft["version"],
                identifier,
                recovered=True,
            )
        else:
            try:
                write(
                    db,
                    ai,
                    identifier,
                    private,
                    draft["title"],
                    draft["body"],
                    turns,
                    created=created,
                )
            except (WriteFailure, AmbiguousNote):
                continue


def saved(identifier: UUID, text: str) -> Entry:
    undo = InlineKeyboardButton(
        text="Отменить действие", callback_data=f"undo:{identifier.hex}"
    )
    return Entry(text, InlineKeyboardMarkup(inline_keyboard=[[undo]]))


def stamp(ai: AI, turn: Turn) -> str:
    return turn.created.astimezone(ZoneInfo(ai.zone)).strftime("%d.%m.%Y %H:%M")


def digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


def reference(doc: Document) -> str:
    return doc.url or f"[[{doc.path.with_suffix('')}]]"


def outline(
    ai: AI, turns: list[Turn], decisions: bool, docs: dict[UUID, Document]
) -> str:
    accepted, ideas, questions, sources = [], [], [], []
    steps: list[str] = []
    for t in turns:
        line = f"- Владелец · {stamp(ai, t)} · {t.question}"
        if t.content.get("statement") == chat_decisions.ACCEPTED:
            accepted.append(line)
        elif decisions:
            continue
        elif t.question.endswith("?"):
            questions.append(line)
        else:
            ideas.append(line)
        if not decisions and (answer := t.content.get("answer")):
            target = steps if "план" in t.question.casefold() else ideas
            target.append(f"- Ассистент · {stamp(ai, t)} · {answer}")
        sources.append(f"- Реплика · {t.id}")
        for ref in t.content["refs"]:
            sources.append(
                f"- {ref['author']} · {reference(docs[UUID(ref['id'])])} · {ref['id']} · {ref['date']}"
            )
        sources.extend("- " + page["url"] for page in t.content.get("pages", []))
    if decisions and not accepted:
        return ""
    sections = {"Решения": accepted}
    if not decisions:
        sections = {
            "Контекст": [turns[0].question],
            "Идеи": ideas,
            **sections,
            "Открытые вопросы": questions,
            "Следующие шаги": steps,
        }
    sections["Основания"] = sources
    return "\n\n".join(
        "## " + title + "\n" + ("\n".join(lines) or "Не указаны.")
        for title, lines in sections.items()
    )


def review(
    db: Connection,
    ai: AI,
    turn: Turn,
    heading: str,
    kind: str,
    version: str,
    body: str,
    *,
    count: int = 0,
    allow: bool = True,
) -> Entry:
    from second_brain import chat

    text = f"{heading}\n{FORMATS[kind]} · локально · $0,00\n\n{body}"
    if len(text.encode("utf-16-le")) > 7900:
        return Entry(
            "Слишком длинный вариант. Сохраните всю переписку через /save_chat."
        )
    key = f"{kind}:{version}"
    options = [
        ("Исправить", f"edit:{key}"),
        ("Подтвердить", f"confirm:{key}:{digest(text)}"),
        ("Отмена", "cancel"),
    ]
    if not allow:
        options.pop(1)
    rows = [
        [
            chat.button(db, ai, turn, 0, label, "save:" + action)
            for label, action in options
        ]
    ]
    rows.extend(
        [
            chat.button(
                db,
                ai,
                turn,
                0,
                f"Исключить {n + 1}",
                f"save:exclude:{key}:{digest(text)}:{n}",
            )
        ]
        for n in range(count)
    )
    return Entry(text, InlineKeyboardMarkup(inline_keyboard=rows))


def selection(
    ai: AI, turn: Turn | None, action: str, preview: str
) -> tuple[Entry, Turn | None]:
    from second_brain import chat

    with psycopg.connect(ai.session.database) as db:
        ai.lock(db)
        mode, _ = privacy_mode(db, *ai.owner[:2])
        if turn is None and action == "menu":
            receipt = db.execute(
                """UPDATE telegram_captures SET chat_recovered=false WHERE note_id=(
                SELECT note_id FROM telegram_captures WHERE bot_id=%s AND chat_id=%s AND voice_mode=%s AND chat_recovered ORDER BY created LIMIT 1
            ) RETURNING note_id""",
                (*ai.owner[:2], mode),
            ).fetchone()
            if receipt:
                return saved(
                    receipt[0],
                    "Запись после прерывания завершена. Проверьте файлы в Obsidian. Для нового сохранения повторите /save_chat.",
                ), None
        private = turn.private if turn else mode
        conversation = turn.conversation if turn else dialogues.current(db, ai, mode)
        row = db.execute(
            "SELECT title,revision FROM chat_dialogues WHERE id=%s AND bot_id=%s AND owner_id=%s AND private=%s",
            (conversation, *ai.owner[:2], private),
        ).fetchone()
        if not row:
            return Entry("Откройте диалог через /chats."), None
        title, revision = row
        docs = scan(db, ai.session, chat=True).documents
        visible = chat_archive.visible(db, ai, private, docs)
        if turn is None:
            turn = next(
                (
                    t
                    for t in reversed(visible.values())
                    if t.conversation == conversation
                ),
                None,
            )
        if (
            not turn
            or visible.get(str(turn.id)) != turn
            or chat.resolve(db, ai, turn) is None
        ):
            return Entry(chat.STALE), None
        command, _, rest = action.partition(":")
        if command in ("confirm", "edit", "edited", "exclude"):
            kind, version, *extra = rest.split(":")
        else:
            kind, version = command, rest
        turns = [t for t in visible.values() if t.conversation == conversation]
        # An earlier answer can become stale, disappear or finish while the
        # dialogue revision stays unchanged. Bind the complete visible set.
        snapshot = digest(
            json.dumps(
                [revision, [(str(t.id), t.content) for t in turns]], sort_keys=True
            )
        )
        if version.startswith("closed."):
            private = True
            snapshot = "closed." + snapshot
        if version and version != snapshot:
            return Entry(chat.STALE), None
        if kind in ("answer", "tasks"):
            turns = [turn]
        elif any(
            str(key) not in visible
            for (key,) in db.execute(
                "SELECT id FROM chat_turns WHERE conversation=%s AND status='done' AND content->>'intent'<>'memory'",
                (conversation,),
            )
        ):
            return Entry(chat.STALE), None
        private |= any(r["private"] for t in turns for r in t.content["refs"])
        if kind != "menu":
            title = f"Диалог {turn.conversation.hex[:8]}"
        heading = (
            ("🔒 " if private else "")
            + f"{title} · {stamp(ai, turns[0])} — {stamp(ai, turns[-1])} · реплик с ответом {len(turns)}"
        )
        if kind == "menu":
            menu_rows = [
                [chat.button(db, ai, turn, 0, label, f"save:{key}:{snapshot}")]
                for key, label in FORMATS.items()
            ]
            return Entry(
                heading + "\nВыбран ответ на вопрос «" + turn.question[:150] + "»",
                InlineKeyboardMarkup(inline_keyboard=menu_rows),
            ), turn
        if kind in ("summary", "decisions", "tasks"):
            if command == "edit":
                prompt = chat.button(db, ai, turn, 0, "", "correct:" + rest)
                return Entry(
                    EDIT, InlineKeyboardMarkup(inline_keyboard=[[prompt]])
                ), turn
            if command in ("confirm", "exclude") and digest(preview) != extra[0]:
                return Entry(chat.STALE), None
            if kind == "tasks":
                if command in ("confirm", "exclude"):
                    lines = [
                        row.split("\n", 1)[0].split(". ", 1)[1]
                        for row in preview.split("\n\n")[1:]
                    ]
                    if command == "exclude":
                        lines.pop(int(extra[1]))
                elif command == "edited":
                    lines = [
                        line.strip() for line in preview.splitlines() if line.strip()
                    ]
                else:
                    lines = chat_tasks.candidates(turn)
                if len(lines) > 20:
                    return Entry("Выберите до 20 строк за раз."), None
                rows = chat_tasks.plan(db, ai, lines)
                body_text = (
                    chat_tasks.describe(ai, rows)
                    if rows
                    else "Нажмите «Исправить» и пришлите поручения по одному на строку."
                )
                allow = bool(rows) and not any(r.warning for r in rows)
                if command == "confirm" and len(extra) > 1:
                    if not allow or body_text != preview.partition("\n\n")[2]:
                        return Entry(chat.STALE), None
                    return chat_tasks.publish(
                        db, ai, turn, private, rows, version, UUID(extra[1])
                    )
                entry = review(
                    db,
                    ai,
                    turn,
                    heading,
                    kind,
                    snapshot,
                    body_text,
                    count=len(rows),
                    allow=allow,
                )
                if command == "confirm" and allow and entry.text == preview:
                    return chat_tasks.publish(db, ai, turn, private, rows, version)
                return entry, turn
            if command == "confirm":
                identifier = uuid4()
                path = write(
                    db,
                    ai,
                    identifier,
                    private,
                    FORMATS[kind],
                    preview,
                    [str(t.id) for t in turns],
                )
                return saved(identifier, f"Сохранено · {path}"), None
            draft = (
                ("Владелец · правка\n" + preview)
                if command == "edited"
                else outline(ai, turns, kind == "decisions", docs)
            )
            if not draft:
                return Entry("Принятых решений в диалоге нет."), None
            return review(db, ai, turn, heading, kind, snapshot, draft), turn
        body = []
        for t in turns:
            if kind == "all":
                body.append(f"## Владелец · {stamp(ai, t)}\n\n{t.question}")
            # Use the same text as Telegram without persisting unused button tokens.
            with db.transaction(force_rollback=True):
                response = chat.render(ai, t, connection=db, full=True)[0].render()[0]
            if response == chat.STALE:
                return Entry(chat.STALE), None
            body.append(f"## Ассистент · {stamp(ai, t)}\n\n{response}")
            for ref in t.content["refs"]:
                doc = docs[UUID(ref["id"])]
                body.append(f"Источник · {ref['author']} · {reference(doc)} · {doc.id}")
        identifier = uuid4()
        path = write(
            db,
            ai,
            identifier,
            private,
            heading,
            "\n\n".join(body),
            [str(t.id) for t in turns],
        )
        return saved(identifier, f"Сохранено · {heading}\n{path}"), None


async def handle(
    bot: Bot, ai: AI, turn: Turn | None = None, action: str = "menu", preview: str = ""
) -> None:
    from second_brain import chat

    try:
        if action == "cancel":
            await bot.send_message(ai.session.owner_id, "Отменено.")
            return
        entry, anchor = await asyncio.to_thread(selection, ai, turn, action, preview)
    except (WriteFailure, AmbiguousNote):
        entry, anchor = (
            Entry("Ошибка записи. Сверьте файлы и повторите через /save_chat."),
            None,
        )
    reply = await bot.send_message(
        ai.session.owner_id,
        entry.text,
        reply_markup=ForceReply(force_reply=True)
        if entry.text == EDIT
        else entry.markup,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )
    if anchor:
        await asyncio.to_thread(chat.rebind, ai, anchor, entry.markup, reply.message_id)


async def correction(bot: Bot, ai: AI, message_id: int, text: str) -> None:
    def claim() -> tuple[Turn, str] | None:
        with psycopg.connect(ai.session.database) as db:
            row = db.execute(
                """DELETE FROM chat_buttons USING chat_turns t WHERE turn_id=t.id AND t.bot_id=%s AND t.owner_id=%s
                AND action LIKE 'correct:%%' AND chat_buttons.message_id=%s AND expires>%s RETURNING turn_id,action""",
                (*ai.owner[:2], message_id, ai.clock()),
            ).fetchone()
            if row and (turn := chat_history.load(db, ai, row[0])):
                _, kind, version = row[1].split(":")
                mode, once = privacy_mode(db, *ai.owner[:2])
                if once:
                    db.execute(
                        "UPDATE capture_privacy SET once=false WHERE bot_id=%s AND owner_id=%s",
                        ai.owner[:2],
                    )
                if mode or once:
                    version = "closed." + version.removeprefix("closed.")
                return turn, f"edited:{kind}:{version}"
        return None

    if result := await asyncio.to_thread(claim):
        await handle(bot, ai, *result, text)
    else:
        await bot.send_message(ai.session.owner_id, dialogues.STALE)
