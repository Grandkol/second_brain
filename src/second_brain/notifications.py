from datetime import datetime, timedelta

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import InlineKeyboardMarkup


async def notify(
    bot: Bot,
    owner_id: int,
    now: datetime,
    text: str,
    markup: InlineKeyboardMarkup | None = None,
) -> tuple[str, datetime | None]:
    try:
        await bot.send_message(owner_id, text, reply_markup=markup)
    except (OSError, TelegramNetworkError, TelegramServerError):
        return "unknown", None
    except TelegramAPIError as error:
        delay = error.retry_after if isinstance(error, TelegramRetryAfter) else 60
        return "rejected", now + timedelta(seconds=max(delay, 60))
    return "sent", None
