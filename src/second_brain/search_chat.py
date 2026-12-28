"""Read-only Telegram search for the authenticated owner."""

import asyncio
import re
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import NamedTuple
from uuid import uuid4

import psycopg
from aiogram import Bot
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
)

from second_brain.search import Location, opened, results
from second_brain.task_versions import TaskSession

PROMPT = "Поиск\n\nПришлите запрос в ответ на это сообщение."
UNAVAILABLE = "Поиск временно недоступен. Нет соединения с базой данных."
EXPIRED = "Это действие устарело. Начните поиск заново."


class Action(NamedTuple):
    token: str
    private: bool
    expires: datetime
    location: Location | None = None


class SearchChat:
    def __init__(self, clock: Callable[[], datetime], zone: str) -> None:
        self.clock = clock
        self.zone = zone
        self.actions: dict[int, Action] = {}

    def action(self, private: bool) -> Action:
        now = self.clock()
        self.actions = {k: v for k, v in self.actions.items() if v.expires > now}
        return Action(f"search:{uuid4().hex}", private, now + timedelta(minutes=15))

    async def prompt(self, bot: Bot, session: TaskSession, private: bool) -> None:
        action = self.action(private)
        sent = await bot.send_message(
            session.owner_id,
            ("🔒 " if private else "") + PROMPT,
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="Отмена", callback_data=action.token)]
                ]
            ),
        )
        self.actions[sent.message_id] = action

    async def choose(
        self, bot: Bot, session: TaskSession, message_id: int, data: str
    ) -> None:
        if data == "search":
            await self.prompt(bot, session, False)
            return
        action = self.actions.get(message_id)
        if not action or action.token != data or action.expires <= self.clock():
            await bot.send_message(session.owner_id, EXPIRED)
            return
        if action.location:
            try:
                text = await asyncio.to_thread(opened, session, action.location)
            except psycopg.Error:
                text = UNAVAILABLE
            except OSError:
                text = EXPIRED
            await bot.send_message(
                session.owner_id,
                text or EXPIRED,
                parse_mode=None,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
            return
        del self.actions[message_id]
        await bot.send_message(session.owner_id, "Поиск отменён.")

    async def message(self, bot: Bot, session: TaskSession, message: Message) -> bool:
        query = (message.text or "").strip()
        reply = message.reply_to_message
        if (
            reply
            and reply.from_user
            and reply.from_user.id == bot.id
            and reply.text in (PROMPT, "🔒 " + PROMPT)
        ):
            action = self.actions.pop(reply.message_id, None)
            if not action or action.expires <= self.clock():
                await bot.send_message(session.owner_id, EXPIRED)
                return True
            private = action.private
        elif message.forward_origin or message.forward_date:
            return False
        elif command := re.match(r"/(search|private)(?:@\w+)?(?:\s+|$)", query):
            private = command[1] == "private"
            query = query[command.end() :]
        else:
            return False
        if not query:
            await self.prompt(bot, session, private)
            return True
        try:
            cards = await asyncio.to_thread(results, session, query, private, self.zone)
        except psycopg.Error:
            await bot.send_message(session.owner_id, UNAVAILABLE)
            return True
        except OSError:
            await bot.send_message(
                session.owner_id, "Обход не завершён. Проверьте доступ к хранилищу."
            )
            return True
        if not cards:
            await bot.send_message(session.owner_id, "Совпадений нет. Измените запрос.")
        for card in cards:
            if not card.location:
                await bot.send_message(session.owner_id, card.text)
                continue
            action = self.action(private)._replace(location=card.location)
            sent = await bot.send_message(
                session.owner_id,
                card.text,
                parse_mode=None,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="Открыть", callback_data=action.token
                            )
                        ]
                    ]
                ),
            )
            self.actions[sent.message_id] = action
        return True
