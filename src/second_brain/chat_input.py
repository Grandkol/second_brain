"""Recognize direct questions only after commands and active workflows."""

import asyncio
import re
from collections.abc import Callable
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import psycopg
from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from second_brain import (
    chat,
    chat_bulk,
    chat_decisions,
    chat_memory,
    chat_save,
    chat_web,
)
from second_brain.ai import AI
from second_brain.delivery import Capture, MessageKey, register_capture
from second_brain.intent import ACTION, local_intent
from second_brain.privacy import privacy_mode
from second_brain.search import State
from second_brain.search_chat import SearchChat
from second_brain.task_batches import mixed_parts

QUESTION = re.compile(
    r"(?i)^(?:а\s+)?(?:(?:в|на|с|о|из|по|для|у)\s+)?"
    r"(?:что|ч[её]м|чего|чему|кто|кого|кем|кому|как|како[йемюя]|какая|какие|каких|каким|какую|"
    r"подробнее|где|куда|когда|сколько|зачем|почему|насч[её]т|помнишь|можно ли|стоит ли|есть ли|"
    r"объясни|сравни|сопоставь|проанализируй|разбери|посоветуй|порекомендуй|расскажи|составь план)\b"
)


LOOKUP = re.compile(
    r"(?is)(?:найди|поищи|ищи)\s+(?:(?:ссылку|заметку|статью)\s+(?:на |про |о )?)?(.+)"
)


def settle_voice_privacy(database: str, key: MessageKey, text: str) -> None:
    # While speech is undecided keep the next delivery protected too.
    if LOOKUP.fullmatch(text.strip()) and chat_web.direct(text.strip()) is None:
        return
    with psycopg.connect(database) as db:
        db.execute(
            """UPDATE capture_privacy SET once=false WHERE bot_id=%s AND owner_id=%s
            AND last_command<%s AND once""",
            key,
        )


def destination(ai: AI, reply_to: int) -> str | None:
    with psycopg.connect(ai.session.database) as db:
        row = db.execute(
            """SELECT 'prompt' FROM chat_prompts WHERE bot_id=%s AND owner_id=%s AND message_id=%s
            UNION ALL SELECT 'turn' FROM chat_receipts WHERE bot_id=%s AND owner_id=%s AND message_id=%s""",
            (*ai.owner[:2], reply_to, *ai.owner[:2], reply_to),
        ).fetchone()
        return str(row[0]) if row else None


async def route(
    bot: Bot,
    ai: AI,
    search: SearchChat,
    message_id: int,
    text: str,
    sent: datetime,
    after_registration: Callable[[], None] | None = None,
    *,
    reply_to: int | None = None,
    voice: bool = False,
) -> bool:
    text = text.strip()
    if mixed_parts(text):
        return False
    if deletion := chat_bulk.REQUEST.fullmatch(text):
        if voice and not await asyncio.to_thread(end_voice, ai, message_id, False):
            return True
        await chat_bulk.handle(bot, ai, deletion[1] or "")
        return True
    if kind := chat_save.REQUESTS.get(text.casefold().rstrip(".!")):
        if voice and not await asyncio.to_thread(end_voice, ai, message_id, False):
            return True
        await chat_save.handle(bot, ai, action=kind)
        return True
    if chat_memory.FORGET.fullmatch(text):
        if (
            not voice
            or await asyncio.to_thread(end_voice, ai, message_id, False) is not None
        ):
            await (
                await asyncio.to_thread(chat_memory.forget, ai, text, message_id)
            ).send(bot, ai)
        return True
    if chat_memory.VIEW.fullmatch(text):
        if (
            not voice
            or await asyncio.to_thread(end_voice, ai, message_id, False) is not None
        ):
            await (await asyncio.to_thread(chat_memory.panel, ai)).send(bot, ai)
        return True
    web = chat_web.direct(text) is not None
    if not web and (lookup := LOOKUP.fullmatch(text)):
        if voice and not await asyncio.to_thread(end_voice, ai, message_id, False):
            return True
        await search.page(bot, ai.session, State(False, lookup[1]))
        return True
    if (
        voice
        and re.search(r"(?i)неразборчиво|не слышно|\[\?\]|…|\.\.\.", text)
        and (web or QUESTION.match(text) or text.endswith("?"))
    ):
        progress = await asyncio.to_thread(end_voice, ai, message_id, True)
        if progress:
            await bot.edit_message_text(
                chat.CORRECTION + "\n\n" + text[:1700],
                chat_id=ai.session.owner_id,
                message_id=progress,
            )
        return True
    target = await asyncio.to_thread(destination, ai, reply_to) if reply_to else None
    followup = (
        target == "turn"
        and local_intent(text) != "task"
        and not re.match(r"(?i)(?:заметка|идея|мысль|напомни)\b", text)
    )
    confirmation = (
        chat_decisions.CONFIRM.match(text)
        and local_intent(text) != "task"
        and await asyncio.to_thread(chat_decisions.responding, ai)
    )
    if (
        chat_memory.PREFERENCE.fullmatch(text)
        or chat_memory.BRIEF.fullmatch(text)
        or web
        or QUESTION.match(text)
        or followup
        or target == "prompt"
        or confirmation
    ):
        await chat.ask(
            bot,
            ai,
            message_id,
            text,
            after_registration,
            reply_to=None if target == "prompt" else reply_to,
            prompt_id=reply_to if target == "prompt" else None,
            captured=voice,
        )
        return True
    if (
        text.endswith("?")
        and not reply_to
        and local_intent(text) is None
        and not re.search(ACTION, text.casefold())
    ):
        await clarify(bot, ai, message_id, text, sent, voice)
        return True
    return False


async def clarify(
    bot: Bot, ai: AI, message_id: int, text: str, sent: datetime, voice: bool
) -> None:
    token = uuid4()
    key = MessageKey(*ai.owner[:2], message_id)

    def accept() -> bool | None:
        with psycopg.connect(ai.session.database) as db:
            if voice:
                row = db.execute(
                    """UPDATE telegram_captures SET chat_choice=%s,pending_text=%s,registered_at=%s,classify=false
                WHERE bot_id=%s AND chat_id=%s AND message_id=%s AND pending_text='' RETURNING private""",
                    (token, text, ai.clock(), *key),
                ).fetchone()
                return bool(row[0]) if row else None
            if register_capture(
                db, key, Capture(sent, text, "note", ai.zone), ai.clock()
            ):
                return None
            row = db.execute(
                """UPDATE telegram_captures SET chat_choice=%s WHERE bot_id=%s AND chat_id=%s AND message_id=%s RETURNING private""",
                (token, *key),
            ).fetchone()
            assert row
            return bool(row[0])

    private = await asyncio.to_thread(accept)
    if private is None:
        return
    rows = [
        [
            InlineKeyboardButton(text=label, callback_data=f"intent:{cmd}:{token.hex}")
            for cmd, label in row
        ]
        for row in (
            (("ask", "Спросить"), ("find", "Найти")),
            (("note", "Сохранить"), ("task", "Задача")),
        )
    ]
    prompt = await bot.send_message(
        key.chat_id,
        ("🔒 " if private else "") + "Что сделать с сообщением?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )

    def bind() -> None:
        with psycopg.connect(ai.session.database) as db:
            db.execute(
                "UPDATE telegram_captures SET progress_id=%s WHERE chat_choice=%s",
                (prompt.message_id, token),
            )

    await asyncio.to_thread(bind)


def choose(
    ai: AI, message_id: int, command: str, token: UUID
) -> tuple[int, str] | None:
    with psycopg.connect(ai.session.database) as db:
        mode, _ = privacy_mode(db, *ai.owner[:2])
        row = db.execute(
            """SELECT message_id,pending_text FROM telegram_captures WHERE bot_id=%s AND chat_id=%s AND chat_choice=%s AND progress_id=%s AND voice_mode=%s AND registered_at + interval '15 minutes'>%s FOR UPDATE""",
            (*ai.owner[:2], token, message_id, mode, ai.clock()),
        ).fetchone()
        if not row:
            return None
        if command != "ask":
            db.execute(
                """UPDATE telegram_captures SET chat_choice=NULL,kind=%s,answered=%s,pending_text=%s
            WHERE chat_choice=%s""",
                (
                    "task" if command == "task" else "note",
                    command == "find",
                    None if command == "find" else row[1],
                    token,
                ),
            )
        return row[0], row[1]


def end_voice(ai: AI, message_id: int, correction: bool) -> int | None:
    with psycopg.connect(ai.session.database) as db:
        mode, _ = privacy_mode(db, *ai.owner[:2])
        row = db.execute(
            """UPDATE telegram_captures SET answered=true,pending_text=NULL WHERE bot_id=%s AND chat_id=%s AND message_id=%s
        AND pending_text='' AND voice_mode=%s RETURNING progress_id, private""",
            (*ai.owner[:2], message_id, mode),
        ).fetchone()
        if row and row[0]:
            if correction:
                db.execute(
                    "INSERT INTO chat_prompts VALUES (%s,%s,%s,%s,%s)",
                    (*ai.owner[:2], row[0], row[1], ai.clock() + timedelta(minutes=15)),
                )
            return int(row[0])
    return None
