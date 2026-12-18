import asyncio
import logging
import os
import re
from contextlib import suppress
from pathlib import Path
from typing import Never

import psycopg
from aiogram import Bot, Dispatcher, loggers
from aiogram.enums import ContentType
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError
from aiogram.types import Message

from second_brain.delivery import (
    Capture,
    MessageKey,
    capture_message,
    initialize,
    mark_answered,
    unanswered,
)
from second_brain.vault import AmbiguousNote, DocumentKind, WriteFailure, save_document

NON_TEXT_INPUT = {
    ContentType.ANIMATION,
    ContentType.AUDIO,
    ContentType.CHECKLIST,
    ContentType.CONTACT,
    ContentType.DICE,
    ContentType.DOCUMENT,
    ContentType.GAME,
    ContentType.INVOICE,
    ContentType.LIVE_PHOTO,
    ContentType.LOCATION,
    ContentType.PAID_MEDIA,
    ContentType.PHOTO,
    ContentType.POLL,
    ContentType.RICH_MESSAGE,
    ContentType.STICKER,
    ContentType.STORY,
    ContentType.VENUE,
    ContentType.VIDEO,
    ContentType.VIDEO_NOTE,
    ContentType.VOICE,
    ContentType.WIDGET,
}


class RegistrationError(Exception):
    pass


def create_dispatcher(
    owner_id: int, vault: Path, database: str | None = None
) -> Dispatcher:
    if database is not None:
        initialize(database)
    dispatcher = Dispatcher(disable_fsm=True)

    @dispatcher.message()
    async def capture(message: Message, bot: Bot) -> None:
        if (
            message.chat.type != "private"
            or message.chat.id != owner_id
            or message.from_user is None
            or message.from_user.id != owner_id
            or message.sender_chat is not None
        ):
            return
        if (
            message.forward_origin
            or message.forward_date
            or message.content_type in NON_TEXT_INPUT
        ):
            await message.answer(
                "Формат пока не поддерживается. Пришлите текст отдельным сообщением."
            )
            return
        text = message.text
        if text is None:
            return
        kind: DocumentKind = "note"
        if command := re.match(r"/(note|task)(?:\s|$)", text):
            if command[1] == "task":
                kind = "task"
            text = text[command.end() :]
        elif any(
            entity.type == "bot_command" and entity.offset == 0
            for entity in message.entities or ()
        ) or re.match(r"\s*/[A-Za-z0-9_]{1,32}(?:@[A-Za-z0-9_]{1,32})?(?:\s|$)", text):
            await message.answer(
                "Команда пока не поддерживается. Для заметки используйте /note с текстом."
            )
            return
        if not text.strip():
            await message.answer(
                "Пришлите текст задачи после /task."
                if kind == "task"
                else "Пришлите текст заметки отдельно или после /note."
            )
            return
        await deliver(bot, message.message_id, Capture(message.date, text, kind))

    @dispatcher.startup()
    async def recover(bot: Bot) -> None:
        if database is not None:
            try:
                ids = await asyncio.to_thread(unanswered, database, bot.id, owner_id)
            except (psycopg.Error, OSError):
                await registration_failed(bot)
            for message_id in ids:
                await deliver(bot, message_id, None)

    def confirmation(kind: DocumentKind, name: str) -> str:
        if kind == "task":
            return f"Задача сохранена на сервере без срока и напоминаний.\n{name}"
        return f"Сохранено на сервере\n{name}"

    async def deliver(bot: Bot, message_id: int, payload: Capture | None) -> None:
        try:
            if database is None:
                assert payload is not None
                name = save_document(
                    vault, payload.created, payload.text, kind=payload.kind
                )
                await bot.send_message(owner_id, confirmation(payload.kind, name))
                return

            key = MessageKey(bot.id, owner_id, message_id)
            try:
                note_id, kind, result = await asyncio.to_thread(
                    capture_message, database, vault, key, payload
                )
            except (psycopg.Error, OSError):
                await registration_failed(bot)
        except AmbiguousNote as error:
            await bot.send_message(
                owner_id,
                f"Не удалось подтвердить запись. Сверьте UUID {error.note_id} и текст "
                "в хранилище с исходным сообщением. Сохраните все версии. "
                "Не переходите по символическим ссылкам.",
            )
            return
        except WriteFailure as failure:
            if isinstance(failure.error, FileExistsError):
                advice = (
                    "Конфликт имён в Inbox. Сравните версии на сервере, включая скрытый "
                    "файл .conflict. Не переходите по символическим ссылкам."
                )
            elif isinstance(failure.error, PermissionError):
                advice = (
                    "Доступ запрещён. Проверьте права бота на хранилище и папку Inbox."
                )
            else:
                advice = (
                    "Не удалось подтвердить запись. Проверьте доступность хранилища, "
                    "свободное место и содержимое Inbox. Затем перезапустите бота."
                )
            await bot.send_message(owner_id, advice)
            return
        if result is None:
            label = "Задача" if kind == "task" else "Заметка"
            await bot.send_message(
                owner_id, f"{label} уже была сохранена на сервере. UUID {note_id}"
            )
        else:
            await bot.send_message(owner_id, confirmation(kind, result))
        await asyncio.to_thread(mark_answered, database, note_id)

    async def registration_failed(bot: Bot) -> Never:
        with suppress(TelegramAPIError, OSError):
            await bot.send_message(
                owner_id,
                "Не удалось проверить сохранение. Проверьте сервер и подключение "
                "к базе данных. Сохраните исходное сообщение до проверки.",
            )
        raise RegistrationError from None

    return dispatcher


def _safe_diagnostic(record: logging.LogRecord) -> bool:
    # aiogram may include the bot URL, an update or a traceback in its logs.
    if record.levelno < logging.WARNING:
        return False
    record.msg = '{"operation":"%s","level":"%s"}'
    record.args = (record.name, record.levelname)
    record.exc_info = record.exc_text = None
    return True


async def _poll(bot: Bot, dispatcher: Dispatcher) -> None:
    async with bot:
        await bot.me()
        await dispatcher.emit_startup(bot=bot)
        offset = None
        while True:
            try:
                updates = await bot.get_updates(
                    offset=offset, timeout=30, allowed_updates=["message"]
                )
                for update in updates:
                    if update.message:
                        await dispatcher.feed_update(bot, update)
                    # Only the next getUpdates request acknowledges this update.
                    offset = update.update_id + 1
            except (TelegramNetworkError, OSError):
                await asyncio.sleep(1)


def main() -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    owner = os.getenv("TELEGRAM_OWNER_ID", "")
    vault = Path(os.getenv("TEST_VAULT_PATH", ""))
    if not re.fullmatch(r"[1-9][0-9]*:[A-Za-z0-9_-]+", token):
        raise SystemExit("Проверьте TELEGRAM_BOT_TOKEN.")
    if not re.fullmatch(r"[1-9][0-9]{0,18}", owner):
        raise SystemExit("Проверьте TELEGRAM_OWNER_ID.")
    if (
        not vault.is_absolute()
        or vault.is_relative_to(Path.cwd())
        or Path.cwd().is_relative_to(vault)
        or vault.resolve() != vault
    ):
        raise SystemExit("Укажите отдельный TEST_VAULT_PATH вне проекта.")
    database = os.getenv("TEST_DATABASE_URL", "").strip()
    if not database:
        raise SystemExit("Укажите TEST_DATABASE_URL.")
    for logger in (loggers.dispatcher, loggers.event, logging.getLogger("psycopg")):
        logger.addFilter(_safe_diagnostic)
    try:
        dispatcher = create_dispatcher(int(owner), vault, database)
        asyncio.run(_poll(Bot(token), dispatcher))
    except (psycopg.Error, RegistrationError):
        raise SystemExit(
            "Проверьте сервер, TEST_DATABASE_URL и доступ к базе данных."
        ) from None
    except Exception:  # noqa: BLE001 - prevent third-party exceptions leaking credentials
        raise SystemExit(
            "Не удалось запустить бота. Проверьте токен и связь с Telegram."
        ) from None


if __name__ == "__main__":
    main()
