"""One Telegram status per registered capture. Zero means delivery is uncertain."""

import asyncio
from contextlib import suppress
from uuid import UUID

import psycopg
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
)

from second_brain.delivery import MessageKey
from second_brain.notifications import heading


def _claim(database: str, key: MessageKey) -> tuple[UUID, bool, bool, bool] | None:
    with psycopg.connect(database) as db:
        row = db.execute(
            """UPDATE telegram_captures SET progress_id=0
               WHERE bot_id=%s AND chat_id=%s AND message_id=%s AND NOT answered
               AND progress_id IS NULL AND cardinality(prompt_ids)=0
               RETURNING note_id,private,analyzing OR pending_text='', batch IS NOT NULL AND plan ? 'ids'""",
            key,
        ).fetchone()
        return (row[0], row[1], row[2], row[3]) if row else None


def _remember(database: str, key: MessageKey, card: int) -> None:
    with psycopg.connect(database) as db:
        db.execute(
            """UPDATE telegram_captures SET progress_id=%s
               WHERE bot_id=%s AND chat_id=%s AND message_id=%s""",
            (card, *key),
        )


async def status(
    bot: Bot, database: str, key: MessageKey, *, voice: bool = False
) -> None:
    row = await asyncio.to_thread(_claim, database, key)
    if not row:
        return
    identifier, private, can_cancel, batch = row
    markup = None
    if can_cancel or batch:
        markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Отменить всё" if batch else "Отменить",
                        callback_data=f"undo:{identifier.hex}"
                        if batch
                        else f"stop:{identifier.hex}",
                    )
                ]
            ]
        )
    text = (
        "Принял голосовое. Расшифровываю…" if voice else "Принял. Разбираю сообщение…"
    )
    with suppress(TelegramAPIError, OSError):
        sent = await bot.send_message(
            key.chat_id, ("🔒 " if private else "") + text, reply_markup=markup
        )
        await asyncio.to_thread(_remember, database, key, sent.message_id)


def _target(database: str, key: MessageKey) -> tuple[int | None, bool]:
    with psycopg.connect(database) as db:
        row = db.execute(
            """SELECT progress_id,registered_at IS NULL FROM telegram_captures
               WHERE bot_id=%s AND chat_id=%s AND message_id=%s""",
            key,
        ).fetchone()
        return (row[0], row[1]) if row else (None, True)


async def finish(
    bot: Bot,
    database: str,
    key: MessageKey,
    text: str,
    markup: InlineKeyboardMarkup | None = None,
) -> int | Message:
    card, legacy = await asyncio.to_thread(_target, database, key)
    if card == 0:
        return 0
    if card:
        try:
            await bot.edit_message_text(
                text,
                chat_id=key.chat_id,
                message_id=card,
                reply_markup=markup,
                entities=heading(text),
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        except TelegramBadRequest as error:
            if "message is not modified" in error.message.lower():
                return card
            await asyncio.to_thread(_remember, database, key, 0)
        except (TelegramAPIError, OSError):
            await asyncio.to_thread(_remember, database, key, 0)
            return card
        else:
            return card
    try:
        sent = await bot.send_message(
            key.chat_id,
            text,
            reply_markup=markup,
            entities=heading(text),
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    except TelegramBadRequest:
        if not card:
            raise
        return 0
    except (TelegramAPIError, OSError):
        if not card:
            if legacy:
                raise
            await asyncio.to_thread(_remember, database, key, 0)
        return 0
    if card:
        await asyncio.to_thread(_remember, database, key, sent.message_id)
    return sent


def cancel(
    database: str, bot_id: int, owner: int, card: int, identifier: UUID
) -> MessageKey | None:
    with psycopg.connect(database) as db:
        row = db.execute(
            """UPDATE telegram_captures SET pending_text=NULL,answered=true,analyzing=false
            WHERE bot_id=%s AND chat_id=%s AND note_id=%s AND progress_id=%s
            AND (analyzing OR pending_text='') AND plan IS NULL AND prompt IS NULL
            RETURNING message_id""",
            (bot_id, owner, identifier, card),
        ).fetchone()
        return MessageKey(bot_id, owner, row[0]) if row else None


def reopen(database: str, bot_id: int, owner: int, token: UUID) -> int | None:
    with psycopg.connect(database) as db:
        row = db.execute(
            """UPDATE telegram_captures SET progress_id=NULL,previous_prompt_ids=previous_prompt_ids || prompt_ids,prompt_ids='{}'
            WHERE bot_id=%s AND chat_id=%s AND prompt=%s AND progress_id=0 AND plan IS NULL
            RETURNING message_id""",
            (bot_id, owner, token),
        ).fetchone()
        return int(row[0]) if row else None
