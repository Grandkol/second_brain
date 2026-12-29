"""Telegram interface for owner-initiated knowledge questions."""

import asyncio
import re
from collections.abc import Callable
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from decimal import Decimal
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
from aiogram.utils.formatting import Text, TextLink, as_list

from second_brain import (
    chat_archive,
    chat_bulk,
    chat_memory,
    chat_model,
    chat_policy,
    chat_save,
    chat_sources,
    chat_tasks,
    chat_topics,
    chat_web,
    dialogues,
    graph_paths,
)
from second_brain import chat_history as history
from second_brain.ai import AI, dollars
from second_brain.ai_provider import Object
from second_brain.articles import accept, register_article
from second_brain.chat_history import Turn
from second_brain.delivery import Capture, MessageKey
from second_brain.privacy import privacy_mode
from second_brain.search import display_title, excerpt
from second_brain.search_documents import Document
from second_brain.task_versions import Connection, TaskSession
from second_brain.tasks import fit

STALE = "Источник или доступ изменился. Обновите ответ через /ask."


def button(
    db: Connection, ai: AI, turn: Turn, message_id: int, label: str, action: str
) -> InlineKeyboardButton:
    token = uuid4()
    db.execute(
        "INSERT INTO chat_buttons VALUES (%s,%s,%s,%s,%s)",
        (token, turn.id, message_id, action, ai.clock() + timedelta(minutes=15)),
    )
    return InlineKeyboardButton(text=label, callback_data=f"chat:{token.hex}")


def resolve(db: Connection, ai: AI, turn: Turn) -> dict[UUID, Document] | None:
    state = ai.lock(db)
    if (
        not chat_policy.ready(db, ai)
        or chat_policy.excluded(db, turn.id)
        or history.load(db, ai, turn.id) != turn
        or turn.status == "stale"
    ):
        return None
    if not history.accessible(db, ai, state, turn):
        return None
    mode = privacy_mode(db, *ai.owner[:2])[0]
    if mode != turn.mode and not (mode and turn.private and turn.status == "done"):
        return None
    docs = chat_sources.current(db, ai, turn.content)
    if docs is None:
        history.invalidate(db, turn.id)
    return docs


def render(
    ai: AI,
    turn: Turn,
    start: int = 0,
    *,
    reopen: bool = False,
    full: bool = False,
    connection: Connection | None = None,
) -> tuple[Text, InlineKeyboardMarkup | None]:
    with (
        nullcontext(connection) if connection else psycopg.connect(ai.session.database)
    ) as db:
        docs = resolve(db, ai, turn)
        if docs is None:
            return Text(STALE), None
        if (
            turn.status not in ("done", "approval", "cancelled")
            or "refs" not in turn.content
        ):
            return Text(
                {
                    "cancelled": "Отменено.",
                    "interrupted": "Операция прервана. Проверьте /budget.",
                    "pending": "Думаю…",
                }.get(turn.status, STALE)
            ), None
        lines = []
        rows = []
        content = turn.content
        if content["intent"] == "memory":
            return Text("Вопрос · ", turn.question), None
        assert turn.progress
        if turn.status == "cancelled":
            lines.append(Text("Отменено."))
        if turn.status == "approval":
            lines.append(
                Text(
                    f"Продолжить? Максимум {dollars(Decimal(content['approval']['maximum']), exact=True)} · Остаток {dollars(Decimal(content['remaining']), exact=True)}"
                )
            )
            rows.append(
                [
                    button(db, ai, turn, turn.progress, "Продолжить", "approve"),
                    button(db, ai, turn, turn.progress, "Отмена", "cancel"),
                ]
            )
        if reopen:
            lines.append(Text("Вопрос · ", fit(turn.question, 350)))
            if neighbors := history.adjacent(db, turn):
                rows.append(
                    [
                        button(db, ai, turn, turn.progress, label, f"turn:{number}")
                        for label, number in neighbors
                    ]
                )
        elif content.get("switched"):
            dialogue = db.execute(
                "SELECT title FROM chat_dialogues WHERE id=%s", (turn.conversation,)
            ).fetchone()
            if dialogue:
                lines.append(Text("Продолжаем диалог · ", dialogue[0]))
        decision = bool(chat_sources.DECISION.search(turn.question))
        if not start and (pages := content.get("pages")):
            lines.append(Text("Интернет · поиск ", content["checked_at"]))
            for index, page in enumerate(pages, 1):
                address = page["url"]
                publication = " · публикация " + page["date"] if page["date"] else ""
                lines.append(
                    Text(
                        TextLink(f"{index}. " + fit(address, 160), url=address),
                        publication,
                    )
                )
                label = "Сохранить ссылку" + (f" {index}" if len(pages) > 1 else "")
                rows.append(
                    [
                        button(
                            db, ai, turn, turn.progress, label, f"bookmark:{index - 1}"
                        )
                    ]
                )
        values = []
        if not start and (preferences := content.get("preferences")):
            facts = chat_memory.entries(db, ai, turn.private)
            values = [facts[UUID(k)]["value"] for k in preferences]
            lines.append(Text("Учтено локально · ", fit(", ".join(values), 320)))
        brief = not full and (content.get("brief") or "короткие ответы" in values)
        clipped = False
        if not start and (answer := content.get("answer")):
            label = "Совет AI" if content["intent"] == "advice" else "Объяснение AI"
            if content.get("pages"):
                label = "Цитата из выдачи"
            shown = answer if full else fit(answer, 350 if brief else 1400)
            clipped = shown != answer
            lines.append(Text(label, " · ", shown))
            if content["intent"] == "advice" and not content.get("pages"):
                lines.append(
                    Text(
                        "Неизвестно · ",
                        content.get("unknown", "какие ограничения ещё важны.")
                        if full
                        else fit(
                            content.get("unknown", "какие ограничения ещё важны."), 350
                        ),
                    )
                )
        if not start and (quote := content.get("quote")):
            lines.append(Text("Ваши слова · ", quote if full else fit(quote, 550)))
        elif (
            not start
            and decision
            and content["intent"] not in ("timeline", "continuation", "choice")
        ):
            lines.append(Text("В доступных материалах ответа нет."))
        if not start and content.get("summary"):
            lines.append(Text(content["summary"]))
        refs = content["refs"]
        if refs and content.get("pages"):
            lines.append(Text("Собственная база"))
        choice = content["intent"] == "choice"
        if choice:
            lines.append(Text("Выберите проект."))
        locked = False
        events = content.get("timeline")
        if events is None:
            events = [{"ref": i} for i in range(len(refs))]
        count = len(events) if full else (1 if brief and not start else 5)
        for n, event in enumerate(events[start : start + count], start + 1):
            label = ""
            if "label" in event:
                stamp = (
                    date.fromisoformat(event["date"]).strftime("%d.%m.%Y")
                    if event["date"]
                    else "дата неизвестна"
                )
                label = f"{event['label']} · {stamp} · "
                if event["label"] == "Принято":
                    label += "Ваши слова · "
            if "turn" in event:
                origin = history.load(db, ai, UUID(event["turn"]))
                if origin:
                    lines.append(Text(label, fit(origin.question, 410)))
                    rows.append(
                        [
                            button(
                                db,
                                ai,
                                turn,
                                turn.progress,
                                f"Реплика {n}",
                                f"origin:{event['turn']}",
                            )
                        ]
                    )
                    if n == 1:
                        rows.append(
                            [
                                button(
                                    db,
                                    ai,
                                    turn,
                                    turn.progress,
                                    "Продолжить тему",
                                    f"resume:{event['turn']}",
                                )
                            ]
                        )
                continue
            i = event["ref"]
            ref = refs[i]
            if ref["private"] and not locked:
                lines.append(Text("🔒 Только локально"))
                locked = True
            doc = docs[UUID(ref["id"])]
            title = fit(display_title(doc), 100 if content.get("pages") else 180)
            if choice:
                title = f"{i + 1}. " + title
            if ref.get("event"):
                title = fit(title, 100) + " · " + ref["event"]
            if doc.url:
                lines.append(TextLink(title, url=doc.url))
            else:
                quote = chat_sources.fragment(doc, ref)
                lines.append(
                    Text(
                        label,
                        title,
                        " · ",
                        fit(quote, 245 if content.get("pages") else 420),
                    )
                )
                if choice:
                    rows.append(
                        [
                            button(
                                db,
                                ai,
                                turn,
                                turn.progress,
                                f"Проект {i + 1}",
                                f"project:{i}",
                            )
                        ]
                    )
                else:
                    rows.append(
                        [button(db, ai, turn, turn.progress, title, f"source:{i}")]
                    )
            if route := ref.get("route"):
                lines.append(Text(graph_paths.via(tuple(map(UUID, route)), docs)))
        if not start:
            for field in ("hypothesis", "cutoff"):
                if content.get(field):
                    lines.append(Text(content[field]))
        if clipped:
            rows.append([button(db, ai, turn, turn.progress, "Подробнее", "detail:0")])
        if start + count < len(events):
            rows.append(
                [
                    button(
                        db,
                        ai,
                        turn,
                        turn.progress,
                        "Ещё источники" if clipped else "Подробнее",
                        f"more:{start + count}",
                    )
                ]
            )
        if (
            not start
            and turn.status == "done"
            and not turn.private
            and ai.provider
            and ai.provider.web
            and (content.get("draft") or chat_web.direct(turn.question) is None)
            and not chat_sources.SECRET.search(turn.question)
        ):
            rows.append(
                [button(db, ai, turn, turn.progress, "Искать в интернете", "web")]
            )
        if (
            not start
            and turn.status == "done"
            and not choice
            and content["intent"] != "week"
        ):
            if chat_topics.pinned(db, ai, turn):
                lines.append(Text("📌 Закреплённая тема"))
                rows.append([button(db, ai, turn, turn.progress, "Открепить", "unpin")])
            else:
                rows.append(
                    [button(db, ai, turn, turn.progress, "Закрепить тему", "pin:120")]
                )
            if reopen and not content.get("timeline"):
                rows.append(
                    [button(db, ai, turn, turn.progress, "Продолжить тему", "resume")]
                )
            if (
                content["intent"] == "continuation"
                and not refs
                and not content.get("summary")
            ):
                lines.append(Text("В доступных материалах ответа нет."))
            if content["intent"] != "timeline" and (origins := content.get("origins")):
                prior = history.load(db, ai, UUID(origins[0]))
                if prior:
                    if prior.content.get("statement"):
                        lines.insert(0, Text("Принято · ", fit(prior.question, 240)))
                    elif not events:
                        lines.append(Text("Тема · ", fit(prior.question, 180)))
                    rows.append(
                        [
                            button(
                                db,
                                ai,
                                turn,
                                turn.progress,
                                "К обсуждению",
                                f"origin:{prior.id}",
                            )
                        ]
                    )
        if turn.status == "done" and not start:
            rows.append(
                [
                    button(
                        db, ai, turn, turn.progress, "Сохранить ответ", "save:answer"
                    ),
                    button(db, ai, turn, turn.progress, "Сохранить…", "save:menu"),
                ]
            )
            if chat_tasks.candidates(turn):
                rows.append(
                    [
                        button(
                            db, ai, turn, turn.progress, "Создать задачи", "save:tasks"
                        )
                    ]
                )
        if not lines:
            lines.append(Text("В доступных материалах ответа нет."))
        if turn.content["partial"]:
            lines.append(Text("Индексация не завершена. Результаты неполные."))
        if cost := content.get("cost"):
            lines.append(Text(cost))
        if notice := content.get("notice"):
            lines.append(Text(notice))
        return as_list(*lines, sep="\n\n"), InlineKeyboardMarkup(
            inline_keyboard=rows
        ) if rows else None


def bind(ai: AI, turn: Turn, message_id: int, token: UUID) -> Turn | None:
    with psycopg.connect(ai.session.database) as db:
        if not db.execute(
            "UPDATE chat_turns SET progress=%s WHERE id=%s AND status='pending'",
            (message_id, turn.id),
        ).rowcount:
            return None
        db.execute(
            "INSERT INTO chat_buttons VALUES (%s,%s,%s,'cancel',%s)",
            (token, turn.id, message_id, ai.clock() + timedelta(minutes=15)),
        )
        history.remember(db, ai, turn, message_id)
        return history.load(db, ai, turn.id)


async def ask(
    bot: Bot,
    ai: AI,
    message_id: int,
    question: str,
    after_registration: Callable[[], None] | None = None,
    *,
    private: bool = False,
    prompt_id: int | None = None,
    captured: bool | UUID = False,
    reply_to: int | None = None,
) -> None:
    kind, question = chat_model.model_kind(question)
    turn = await asyncio.to_thread(
        history.register,
        ai,
        message_id,
        question,
        private,
        kind,
        prompt_id,
        captured,
        reply_to,
    )
    if not turn:
        return
    if after_registration:
        after_registration()
    owner = ai.session.owner_id
    if turn.status == "done":
        notice = (
            "Только для этого ответа."
            if turn.content["trait"].get("observed")
            else "Предпочтение сохранено. Проверить /memory."
        )
        sent = await bot.send_message(owner, ("🔒 " if turn.private else "") + notice)
        await asyncio.to_thread(rebind, ai, turn, None, sent.message_id)
        return
    token = uuid4()
    cancel = InlineKeyboardButton(text="Отмена", callback_data=f"chat:{token.hex}")
    status = "🔒 Думаю…" if turn.private else "Думаю…"
    markup = InlineKeyboardMarkup(inline_keyboard=[[cancel]])
    progress = turn.progress
    if progress:
        await bot.edit_message_text(
            status, chat_id=owner, message_id=progress, reply_markup=markup
        )
    else:
        sent = await bot.send_message(owner, status, reply_markup=markup)
        progress = sent.message_id
    turn = await asyncio.to_thread(bind, ai, turn, progress, token)
    if not turn:
        return
    content = await asyncio.to_thread(chat_sources.select, ai, turn)
    turn = await asyncio.to_thread(history.stage, ai, turn, content)
    if turn:
        await complete(bot, ai, turn, progress, content)


async def complete(
    bot: Bot,
    ai: AI,
    turn: Turn,
    message_id: int,
    content: Object,
    *,
    approved: bool = False,
) -> None:
    content = await asyncio.to_thread(
        chat_model.generate, ai, turn, content, approved=approved
    )
    if "approval" not in content:
        content.pop("guard", None)
    done = await asyncio.to_thread(history.finish, ai, turn, message_id, content)
    if done:
        await edit(bot, ai, done, message_id)


async def edit(bot: Bot, ai: AI, turn: Turn, message_id: int, start: int = 0) -> None:
    owner = ai.session.owner_id
    text, markup = await asyncio.to_thread(render, ai, turn, start)
    body, entities = text.render()
    await bot.edit_message_text(
        body,
        chat_id=owner,
        message_id=message_id,
        reply_markup=markup,
        entities=entities,
        parse_mode=None,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


def rebind(
    ai: AI, turn: Turn, markup: InlineKeyboardMarkup | None, message_id: int
) -> None:
    tokens = [
        UUID(b.callback_data[5:])
        for row in (markup.inline_keyboard if markup else [])
        for b in row
        if b.callback_data and b.callback_data.startswith("chat:")
    ]
    with psycopg.connect(ai.session.database) as db:
        history.remember(db, ai, turn, message_id)
        db.execute(
            "UPDATE chat_buttons SET message_id=%s WHERE token=ANY(%s::uuid[])",
            (message_id, tokens),
        )


async def reopen(bot: Bot, ai: AI, turn: Turn) -> None:
    text, markup = await asyncio.to_thread(render, ai, turn, reopen=True)
    body, entities = text.render()
    sent = await bot.send_message(
        ai.session.owner_id,
        body,
        entities=entities,
        parse_mode=None,
        reply_markup=markup,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )
    await asyncio.to_thread(rebind, ai, turn, markup, sent.message_id)


CORRECTION = "Проверьте расшифровку и ответьте полным текстом вопроса."
PROMPT = "Пришлите вопрос в ответ на это сообщение. Обычный вопрос при включённом чате может быть передан в OpenAI."


async def prompt(
    bot: Bot, session: TaskSession, now: datetime, private: bool = False
) -> None:
    sent = await bot.send_message(
        session.owner_id, PROMPT, reply_markup=ForceReply(force_reply=True)
    )

    def remember() -> None:
        with psycopg.connect(session.database) as db:
            mode, _ = privacy_mode(db, *session[2:])
            db.execute(
                "INSERT INTO chat_prompts VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                (
                    *session[2:],
                    sent.message_id,
                    mode or private,
                    now + timedelta(minutes=15),
                ),
            )

    await asyncio.to_thread(remember)


async def show_dialogues(
    bot: Bot,
    ai: AI,
    message_id: int | None = None,
    token: UUID | None = None,
    *,
    title: str = "",
) -> None:
    selected = (
        await asyncio.to_thread(dialogues.choose, ai, message_id, token, title)
        if message_id
        else 0
    )
    panel = (
        await asyncio.to_thread(dialogues.listing, ai, selected)
        if isinstance(selected, int)
        else selected
    )

    def load() -> Turn | None:
        assert panel.turn
        with psycopg.connect(ai.session.database) as db:
            return history.load(db, ai, panel.turn)

    turn = await asyncio.to_thread(load) if panel.turn else None
    if turn and isinstance(selected, int):
        response, _ = await asyncio.to_thread(render, ai, turn, reopen=True)
        panel.text += "\n\n" + fit(response.render()[0], 1000)
    await panel.send(bot, ai)
    if turn and not isinstance(selected, int):
        await reopen(bot, ai, turn)


async def message(
    bot: Bot, ai: AI, message: Message, after_registration: Callable[[], None] | None
) -> bool:
    if message.forward_origin or message.forward_date:
        return False
    text = (message.text or "").strip()
    if chat_web.quoted(message):
        question = chat_model.model_kind(text.removeprefix("/ask").strip())[1]
        if (
            chat_memory.FORGET.fullmatch(question)
            or chat_memory.PREFERENCE.fullmatch(question)
            or chat_memory.BRIEF.fullmatch(question)
        ):
            await bot.send_message(
                ai.session.owner_id, "Для изменения памяти пришлите просьбу без цитаты."
            )
            return True
    if (reply := message.reply_to_message) and (
        reply.from_user
        and reply.from_user.id == bot.id
        and reply.text == chat_save.EDIT
        and text
        and not text.startswith("/")
    ):
        await chat_save.correction(bot, ai, reply.message_id, text)
        return True
    if trash := re.fullmatch(r"/trash(?:\s+([1-9]\d{0,6}))?", text):
        await chat_bulk.handle(bot, ai, action="list", message=int(trash[1] or "1"))
        return True
    if text == "/save_chat":
        await chat_save.handle(bot, ai)
        return True
    if text == "/memory":
        await (await asyncio.to_thread(chat_memory.panel, ai)).send(bot, ai)
        return True
    if text == "/ask":
        await prompt(bot, ai.session, ai.clock())
        return True
    reply = message.reply_to_message
    if (
        chat_web.quoted(message)
        and chat_web.direct(chat_model.model_kind(text.removeprefix("/ask").strip())[1])
        is not None
    ):
        await bot.send_message(
            ai.session.owner_id,
            "Для поиска в интернете пришлите публичную фразу без цитаты.",
        )
        return True
    if (
        text
        and not text.startswith("/")
        and reply
        and reply.from_user
        and reply.from_user.id == bot.id
        and (reply.text == PROMPT or (reply.text or "").startswith(CORRECTION))
    ):
        await ask(
            bot,
            ai,
            message.message_id,
            text,
            after_registration,
            prompt_id=reply.message_id,
        )
        return True
    if text == "/new":
        notice = await asyncio.to_thread(dialogues.start, ai, message.message_id)
        if notice:
            await bot.send_message(ai.session.owner_id, notice)
        return True
    if text == "/chats":
        await show_dialogues(bot, ai)
        return True
    if (
        reply
        and reply.from_user
        and reply.from_user.id == bot.id
        and reply.text == dialogues.RENAME
        and text
        and not text.startswith("/")
    ):
        await show_dialogues(bot, ai, reply.message_id, title=text)
        return True
    if found := chat_model.ASK.fullmatch(text):
        await ask(
            bot,
            ai,
            message.message_id,
            found[1],
            after_registration,
            private=bool(message.external_reply),
            reply_to=reply.message_id if reply else None,
        )
        return True
    return False


class Action(NamedTuple):
    turn: Turn
    command: str
    argument: str = ""


def action(ai: AI, message_id: int, token: UUID) -> Action | None:
    with psycopg.connect(ai.session.database) as db:
        row = db.execute(
            """SELECT turn_id,action FROM chat_buttons WHERE token=%s AND message_id=%s AND expires>%s""",
            (token, message_id, ai.clock()),
        ).fetchone()
        if row and (turn := history.load(db, ai, row[0])):
            command, _, argument = row[1].partition(":")
            if command in ("origin", "resume") and argument:
                if resolve(db, ai, turn) is None:
                    return None
                original = history.load(db, ai, UUID(argument))
                if (
                    not original
                    or resolve(db, ai, original) is None
                    or original.private != privacy_mode(db, *ai.owner[:2])[0]
                ):
                    return None
                if command == "resume":
                    if not db.execute(
                        "DELETE FROM chat_buttons WHERE token=%s", (token,)
                    ).rowcount:
                        return None
                    chat_archive.resume(db, ai, original)
                    return Action(original, "resume")
                return Action(original, "origin")
            if command in ("resume", "unpin", "pin", "project"):
                if (
                    turn.status != "done"
                    or (docs := resolve(db, ai, turn)) is None
                    or privacy_mode(db, *ai.owner[:2])[0] != turn.private
                ):
                    return None
                if not db.execute(
                    "DELETE FROM chat_buttons WHERE token=%s", (token,)
                ).rowcount:
                    return None
                if command == "resume":
                    chat_archive.resume(db, ai, turn)
                elif command == "unpin":
                    if not chat_topics.pinned(db, ai, turn):
                        return None
                    db.execute(
                        "DELETE FROM chat_focus WHERE conversation=%s",
                        (turn.conversation,),
                    )
                elif command == "pin":
                    chat_topics.pin(db, ai, turn, int(argument))
                elif turn.content["intent"] == "choice":
                    turn = chat_topics.choose(db, ai, turn, int(argument), docs)
                else:
                    return None
            if command == "save":
                if not db.execute(
                    "DELETE FROM chat_buttons WHERE token=%s", (token,)
                ).rowcount:
                    return None
                if argument.startswith(("confirm:", "edit:", "cancel", "exclude:")):
                    db.execute(
                        "DELETE FROM chat_buttons WHERE turn_id=%s AND message_id=%s AND action LIKE 'save:%%'",
                        (turn.id, message_id),
                    )
            if command in ("web", "bookmark"):
                if turn.status != "done" or resolve(db, ai, turn) is None:
                    return None
                if not db.execute(
                    "DELETE FROM chat_buttons WHERE turn_id=%s AND action=%s",
                    (turn.id, row[1]),
                ).rowcount:
                    return None
            if command in ("approve", "cancel"):
                ai.lock(db)
                if (
                    turn.status not in ("pending", "approval")
                    or (command == "approve" and turn.status != "approval")
                    or turn.mode != privacy_mode(db, *ai.owner[:2])[0]
                ):
                    return None
                if not db.execute(
                    "UPDATE chat_turns SET status=%s WHERE id=%s AND status=%s",
                    (
                        "pending" if command == "approve" else "cancelled",
                        turn.id,
                        turn.status,
                    ),
                ).rowcount:
                    return None
                if command == "cancel":
                    ai.release_answer(db, turn.id)
                db.execute("DELETE FROM chat_buttons WHERE turn_id=%s", (turn.id,))
                turn = history.load(db, ai, row[0])
                assert turn
            return Action(turn, command, argument)
    return None


def detail(
    ai: AI, turn: Turn, message_id: int, offset: int
) -> tuple[str, InlineKeyboardMarkup | None]:
    with psycopg.connect(ai.session.database) as db:
        if resolve(db, ai, turn) is None:
            return STALE, None
        body = str(turn.content["answer"])[offset:]
        page = fit(body, 6800)
        rows = [
            [
                button(db, ai, turn, message_id, "Сохранить ответ", "save:answer"),
                button(db, ai, turn, message_id, "К ответу", "more:0"),
            ]
        ]
        if page != body:
            rows.insert(
                0,
                [
                    button(
                        db,
                        ai,
                        turn,
                        message_id,
                        "Подробнее",
                        f"detail:{offset + len(page) - 1}",
                    )
                ],
            )
        label = "Цитата из выдачи" if turn.content.get("pages") else "Ответ AI"
        return label + " · " + page, InlineKeyboardMarkup(inline_keyboard=rows)


def source(ai: AI, turn: Turn, index: int) -> str:
    with psycopg.connect(ai.session.database) as db:
        docs = resolve(db, ai, turn)
        if docs is not None:
            ref = turn.content["refs"][index]
            doc = docs[UUID(ref["id"])]
            return (
                f"{display_title(doc)} · {ref['author']} {ref['date']}\n\n"
                + excerpt(doc.body, ref["offset"], 1600)
            )
    return STALE


async def choose(bot: Bot, ai: AI, message_id: int, data: str, preview: str) -> None:
    if found := re.fullmatch("chat:([0-9a-f]{32})", data):
        selected = await asyncio.to_thread(action, ai, message_id, UUID(found[1]))
        text = STALE
        if selected:
            turn, command, argument = selected
            if command == "save":
                await chat_save.handle(bot, ai, turn, argument, preview)
                return
            if command == "origin":
                await reopen(bot, ai, turn)
                return
            if command == "project":
                await edit(bot, ai, turn, message_id)
                return
            if command == "unpin":
                await bot.send_message(ai.session.owner_id, "Тема откреплена.")
                return
            if command == "pin":
                with psycopg.connect(ai.session.database) as db:
                    options = [
                        button(db, ai, turn, message_id, label, f"pin:{minutes}")
                        for minutes, label in chat_topics.DURATIONS.items()
                    ]
                    options.append(
                        button(db, ai, turn, message_id, "Открепить", "unpin")
                    )
                sent = await bot.send_message(
                    ai.session.owner_id,
                    "📌 "
                    + fit(turn.question, 150)
                    + " · "
                    + chat_topics.DURATIONS[int(argument)],
                    reply_markup=InlineKeyboardMarkup(
                        inline_keyboard=[options[:3], options[3:]]
                    ),
                )
                await asyncio.to_thread(
                    rebind,
                    ai,
                    turn,
                    InlineKeyboardMarkup(inline_keyboard=[options]),
                    sent.message_id,
                )
                return
            if command == "resume":
                await bot.send_message(
                    ai.session.owner_id,
                    "Продолжаем диалог · " + fit(turn.question, 180),
                )
                return
            if command == "web" and turn.progress:
                # The original bot message is the stable delivery id of this one-off action.
                query = turn.content.get("draft") or turn.question
                await ask(
                    bot,
                    ai,
                    turn.progress,
                    "Поищи в интернете " + query,
                    reply_to=turn.progress,
                )
                return
            if command == "approve":
                token = uuid4()
                cancel = InlineKeyboardButton(
                    text="Отмена", callback_data=f"chat:{token.hex}"
                )
                bound = await asyncio.to_thread(bind, ai, turn, message_id, token)
                if not bound:
                    return
                await bot.edit_message_text(
                    "Думаю…",
                    chat_id=ai.session.owner_id,
                    message_id=message_id,
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[cancel]]),
                )
                await complete(
                    bot,
                    ai,
                    bound,
                    message_id,
                    {k: v for k, v in turn.content.items() if k != "approval"},
                    approved=True,
                )
                return
            if command == "cancel":
                await edit(bot, ai, turn, message_id)
                return
            if command not in ("turn", "bookmark", "detail", "more", "source"):
                return
            index = int(argument)
            if command == "turn":
                other = await asyncio.to_thread(history.neighbor, ai, turn, index)
                if other:
                    await reopen(bot, ai, other)
                return
            if command == "bookmark":
                url = turn.content["pages"][index]["url"]
                now = ai.clock()
                article = await asyncio.to_thread(
                    register_article,
                    ai.session.database,
                    ai.session.vault,
                    MessageKey(*ai.owner[:2], -(turn.message_id * 10 + index + 1)),
                    Capture(now, url, "note", ai.zone),
                    url,
                    now,
                )
                if isinstance(article, tuple):
                    await accept(
                        bot, ai.session.owner_id, ai.session.database, *article
                    )
                return
            if command == "detail":
                body, markup = await asyncio.to_thread(
                    detail, ai, turn, message_id, index
                )
                await bot.edit_message_text(
                    body,
                    chat_id=ai.session.owner_id,
                    message_id=message_id,
                    reply_markup=markup,
                    parse_mode=None,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
                return
            if command == "more":
                await edit(bot, ai, turn, message_id, index)
                return
            text = await asyncio.to_thread(source, ai, turn, index)
        await bot.send_message(
            ai.session.owner_id,
            text,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
