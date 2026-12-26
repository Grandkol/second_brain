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
    result = (
        [
            MessageEntity(
                type="bold", offset=0, length=len(first.encode("utf-16-le")) // 2
            )
        ]
        if first
        else []
    )

    hour = text.partition("\n\n")[2].partition("\n")[0]
    if hour and first.startswith(("Ближайшее дело · ", "Дела на сегодня · ")):
        result.append(
            MessageEntity(
                type="bold",
                offset=result[0].length + 2,
                length=len(hour.encode("utf-16-le")) // 2,
            )
        )
    return result


async def notify(
    bot: Bot,
    owner_id: int,
    now: datetime,
    text: str,
    markup: InlineKeyboardMarkup | None = None,
    *,
    bold_title: bool = False,
) -> tuple[str, datetime | None]:
    entities = heading(text)
    if bold_title:
        title = text.split("\n\n")[1]
        entities.append(
            MessageEntity(
                type="bold",
                offset=entities[0].length + 2,
                length=len(title.encode("utf-16-le")) // 2,
            )
        )
    try:
        await bot.send_message(
            owner_id,
            text,
            entities=entities,
            reply_markup=markup,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    except (OSError, TelegramNetworkError, TelegramServerError):
        return "unknown", None
    except TelegramAPIError as error:
        delay = error.retry_after if isinstance(error, TelegramRetryAfter) else 60
        return "rejected", now + timedelta(seconds=max(delay, 60))
    return "sent", None
