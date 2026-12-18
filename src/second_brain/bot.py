import logging
import os
import re
from pathlib import Path

from aiogram import Bot, Dispatcher, loggers
from aiogram.enums import ContentType
from aiogram.types import Message

from second_brain.vault import save_note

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


def create_dispatcher(owner_id: int, vault: Path) -> Dispatcher:
    dispatcher = Dispatcher(disable_fsm=True)

    @dispatcher.message()
    async def capture(message: Message) -> None:
        if (
            message.chat.type != "private"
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
        if command := re.match(r"/note(?:\s|$)", text):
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
            await message.answer("Пришлите текст заметки отдельно или после /note.")
            return
        try:
            name = save_note(vault, message.date, text)
        except FileExistsError:
            await message.answer(
                "Конфликт имён в Inbox. Сравните версии на сервере, включая скрытый "
                "файл .conflict. Не переходите по символическим ссылкам."
            )
            return
        except PermissionError:
            await message.answer(
                "Доступ запрещён. Проверьте права бота на хранилище и папку Inbox."
            )
            return
        except OSError:
            await message.answer(
                "Не удалось подтвердить запись. Проверьте доступность хранилища, "
                "свободное место и содержимое Inbox перед повтором."
            )
            return
        await message.answer(f"Сохранено на сервере\n{name}")

    return dispatcher


def _safe_diagnostic(record: logging.LogRecord) -> bool:
    # aiogram may include the bot URL, an update or a traceback in its logs.
    if record.levelno < logging.WARNING:
        return False
    record.msg = '{"operation":"%s","level":"%s"}'
    record.args = (record.name, record.levelname)
    record.exc_info = record.exc_text = None
    return True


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
    for logger in (loggers.dispatcher, loggers.event):
        logger.addFilter(_safe_diagnostic)
    dispatcher = create_dispatcher(int(owner), vault)
    try:
        dispatcher.run_polling(Bot(token), handle_as_tasks=False)
    except Exception:  # noqa: BLE001 - prevent third-party exceptions leaking credentials
        raise SystemExit(
            "Не удалось запустить бота. Проверьте токен и связь с Telegram."
        ) from None


if __name__ == "__main__":
    main()
