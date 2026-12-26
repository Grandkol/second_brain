import asyncio
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from aiogram import Bot
from aiogram.methods import AnswerCallbackQuery, SendMessage
from aiogram.types import Chat, InlineKeyboardMarkup, Message, Update
from ruamel.yaml import YAML

from second_brain.bot import create_dispatcher
from second_brain.recognition import Fast
from second_brain.voice import Speech
from tests.test_capture import DATABASE, OWNER, TOKEN, incoming

DB = DATABASE + " dbname=recovery"


class Scenario:
    def __init__(
        self,
        vault: Path,
        zone: str = "Europe/Moscow",
        *,
        fast: Fast | None = None,
        speech: Speech | None = None,
    ) -> None:
        self.fast = fast
        self.speech = speech
        self.zone = zone
        self.vault = vault
        self.bot = Bot(TOKEN)
        self.sent = datetime.fromisoformat("2026-10-05T23:30+03:00")
        self.now = datetime.fromisoformat("2026-10-06T00:30+03:00")
        self.messages: list[SendMessage] = []
        self.restart()

    def restart(self) -> None:
        self.dispatcher = create_dispatcher(
            OWNER,
            self.vault,
            DB,
            clock=lambda: self.now,
            zone=self.zone,
            fast=self.fast,
            speech=self.speech,
        )
        with patch.object(self.bot.session, "make_request", side_effect=self.exchange):
            asyncio.run(self.dispatcher.emit_startup(bot=self.bot))

    async def exchange(self, bot: Bot, method: object, **kwargs: object) -> object:
        if isinstance(method, AnswerCallbackQuery):
            return True
        assert isinstance(method, SendMessage) and method.chat_id == OWNER
        self.messages.append(method)
        return Message(
            message_id=100 + len(self.messages),
            date=self.now,
            chat=Chat(id=OWNER, type="private"),
            text=method.text,
        )

    def click(
        self,
        reply: SendMessage,
        label: str,
        *,
        sender: int = OWNER,
        group: bool = False,
        query: str = "q",
    ) -> None:
        assert isinstance(reply.reply_markup, InlineKeyboardMarkup)
        (data,) = [
            button.callback_data
            for row in reply.reply_markup.inline_keyboard
            for button in row
            if button.text == label
        ]
        message = incoming(
            message_id=101, chat={"id": OWNER, "type": "group" if group else "private"}
        ).message
        self.feed(
            Update.model_validate(
                {
                    "update_id": 5,
                    "callback_query": {
                        "id": query,
                        "from": {"id": sender, "is_bot": False, "first_name": "Test"},
                        "message": message,
                        "data": data,
                        "chat_instance": "test",
                    },
                }
            )
        )

    def feed(self, update: Update) -> None:
        with patch.object(self.bot.session, "make_request", side_effect=self.exchange):
            asyncio.run(self.dispatcher.feed_update(self.bot, update))

    def message(self, text: str, message_id: int = 2) -> SendMessage:
        self.feed(incoming(text=text, message_id=message_id, date=self.sent))
        return self.messages[-1]

    def open_task(self, listing: SendMessage, number: int = 1) -> SendMessage:
        self.click(listing, f"Открыть {number}")
        return self.messages[-1]

    def reschedule(self, card: SendMessage, choice: str) -> None:
        self.click(card, "Перенести срок")
        self.click(self.messages[-1], choice)

    def close_from_alarm(self, alarm: SendMessage, button: str) -> None:
        if button == "Выполнено":
            self.click(alarm, "Готово")
        else:
            self.click(alarm, "Открыть задачу")
            self.click(self.messages[-1], button)
            self.click(self.messages[-1], "Подтвердить отмену")

    def read(self) -> dict[str, object]:
        (task,) = self.vault.rglob("*.md")
        header, body = task.read_text()[4:].split("\n---\n", 1)
        return {**YAML(typ="safe").load(header), "body": body}

    def tick(self, at: str, workers: int = 1) -> list[SendMessage]:
        from second_brain.reminders import send_due

        self.now = datetime.fromisoformat(at)
        start = len(self.messages)

        async def run() -> None:
            await asyncio.gather(
                *(
                    send_due(self.bot, OWNER, self.vault, DB, self.now)
                    for _ in range(workers)
                )
            )

        with patch.object(self.bot.session, "make_request", side_effect=self.exchange):
            asyncio.run(run())
        return self.messages[start:]
