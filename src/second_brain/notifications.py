from datetime import datetime, timedelta

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import InlineKeyboardMarkup, LinkPreviewOptions, MessageEntity


def heading(text: str) -> list[MessageEntity]:
    # Telegram counts offsets in UTF-16 code units, including emoji.
    first = text.partition("\n")[0]
    return (
        [
            MessageEntity(
                type="bold", offset=0, length=len(first.encode("utf-16-le")) // 2
            )
        ]
        if first
        else []
    )


async def notify(
    bot: Bot,
    owner_id: int,
    now: datetime,
    text: str,
    markup: InlineKeyboardMarkup | None = None,
) -> tuple[str, datetime | None]:
    try:
        await bot.send_message(
            owner_id,
            text,
            entities=heading(text),
            reply_markup=markup,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    except (OSError, TelegramNetworkError, TelegramServerError):
        return "unknown", None
    except TelegramAPIError as error:
        delay = error.retry_after if isinstance(error, TelegramRetryAfter) else 60
        return "rejected", now + timedelta(seconds=max(delay, 60))
    return "sent", None
